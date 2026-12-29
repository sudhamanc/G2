"""Local integration suite: fail-closed matrix for the archetype registry (V-3).

Task 8.2 of ``add-archetype-registry``. Every comparison between registry state
and the peer catalogs is **fail closed**: a timeout, 5xx, 401/403, redirect,
malformed or oversize response, SSM parameter failure, resolved URL outside the
allowlist, a collection not exhausted within the page/time budget (10-page cap
or shared deadline), inconsistent ``X-Total-Count`` headers, or exhausted OCC
retries maps to a contained ``503`` naming the peer — with nothing stored,
changed, audited or written to the outbox.

The failure injection uses the **real** bounded clients:

- ``service_catalog.product_catalog_client.ProductCatalogClient`` with an
  injected ``connection_factory`` (page cap, deadline expiry, inconsistent
  headers, non-200, timeout, malformed, oversize) — exercised through every
  guarded route (archetype retirement, archetype guarded edit, modifier
  retirement, modifier domain edit) and the resolution single GET.
- ``product_catalog.service_catalog_client.ServiceCatalogClient`` with
  injected ``parameter_resolver`` + ``connection_factory`` (SSM missing/
  malformed, allowlist rejections, timeout, non-200, redirect, malformed,
  oversize, header injection) — exercised through declaration create, patch,
  transition and promotion rollback.

Also pinned here: OCC retry exhaustion → 503 with no outbox row, and the
V-4/R-3 legacy-row contract (an active version without a declaration reads
without one, and the registry guards ignore it).

Run (from the repository root)::

    uv run pytest tests/integration/test_archetype_registry_fail_closed_local.py -q
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))

import product_catalog_wsgi as pc  # noqa: E402
import service_catalog_wsgi as sc  # noqa: E402
from galaxy_common.auth import Caller  # noqa: E402
from galaxy_common.tmf import TmfApiError, TmfErrorKind  # noqa: E402
from product_catalog import deps as pc_deps  # noqa: E402
from product_catalog.service_catalog_client import (  # noqa: E402
    ServiceCatalogClient,
    reset_endpoint_cache,
)
from service_catalog import deps as sc_deps  # noqa: E402
from service_catalog.product_catalog_client import (  # noqa: E402
    ModifierDeclarationView,
    ProductCatalogClient,
    ProductSpecView,
)

_AWS_ENV_KEYS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
for _k in _AWS_ENV_KEYS:
    if os.environ.get(_k) == "testing":
        os.environ.pop(_k, None)


@pytest.fixture(scope="module", autouse=True)
def _scoped_testing_credentials() -> Any:
    saved = {k: os.environ.pop(k, None) for k in _AWS_ENV_KEYS}
    os.environ["AWS_ACCESS_KEY_ID"] = "testing"
    os.environ["AWS_SECRET_ACCESS_KEY"] = "testing"
    yield
    for k, v in saved.items():
        if v is not None:
            os.environ[k] = v
        else:
            os.environ.pop(k, None)


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_table() -> Any:
    import boto3
    from moto import mock_aws

    # Same table name as test_archetype_registry_local.py: the idempotency
    # gateways cache their DynamoDB table name on first use, so both modules
    # must address one table when collected in a single pytest process.
    table = "galaxy-idempotency-ar-local"
    previous = os.environ.get("IDEMPOTENCY_TABLE_NAME")
    os.environ["IDEMPOTENCY_TABLE_NAME"] = table
    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=table,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        try:
            yield
        finally:
            if previous is None:
                os.environ.pop("IDEMPOTENCY_TABLE_NAME", None)
            else:
                os.environ["IDEMPOTENCY_TABLE_NAME"] = previous


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Fresh seeded state, an empty idempotency table and a cleared endpoint
    cache before every test."""
    pc.reset_harness()
    sc.reset_harness()
    _clear_idempotency_table()
    reset_endpoint_cache()
    monkeypatch.setenv(
        "GALAXY_SERVICE_CATALOG_ENDPOINT_PARAMETER",
        "/galaxy/dev/service-catalog/api-endpoint",
    )
    yield
    reset_endpoint_cache()


def _clear_idempotency_table() -> None:
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    table = os.environ["IDEMPOTENCY_TABLE_NAME"]
    desc = client.describe_table(TableName=table)["Table"]
    key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
    start_key: dict[str, Any] | None = None
    while True:
        resp = client.scan(
            TableName=table, **({"ExclusiveStartKey": start_key} if start_key else {})
        )
        for item in resp.get("Items", []):
            client.delete_item(TableName=table, Key={a: item[a] for a in key_attrs})
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            break


SC_API = "/tmf-api/serviceCatalogManagement/v5"
PC_API = "/tmf-api/productCatalogManagement/v5"
ARCHETYPES = f"{SC_API}/archetype"
MODIFIERS = f"{SC_API}/modifier"
RESOLUTION = f"{SC_API}/archetypeResolution"
PC_SPECS = f"{PC_API}/productSpecification"
PC_PROMOTIONS = f"{PC_API}/promotionRequest"
PC_AUDIT = f"{PC_API}/auditRecord"

IDS = sc.registry_ids()
PC_BASE_URL = "https://product-catalog.example/tmf-api/productCatalogManagement/v5"
SC_BASE_URL = "https://sc.execute-api.us-east-2.amazonaws.com/tmf-api/serviceCatalogManagement/v5"
VALID_COLLECTION_PATH = "/tmf-api/productCatalogManagement/v5/productSpecification"
ARCHETYPE_CODE = "managed-hardware-service"
ARCHETYPE_MANAGED_MODIFIERS = (
    "siteBound",
    "equipmentOwnership",
    "delivery",
    "buildRequired",
    "billingModel",
    "install",
    "highAvailability",
    "quantitySeat",
)


# ===========================================================================
# Fake HTTP transport (stdlib http.client compatible)
# ===========================================================================


class _FakeSock:
    def __init__(self) -> None:
        self.timeout: float | None = None

    def settimeout(self, timeout: float) -> None:
        self.timeout = timeout


class _FakeResponse:
    def __init__(
        self, status: int = 200, body: bytes = b"[]", headers: dict[str, str] | None = None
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
    """A scripted http.client connection; ``script`` is a response, callable
    ``(path, headers) -> response``, or an exception raised on ``connect``."""

    def __init__(self, script: Any, recorded_paths: list[str]) -> None:
        self.script = script
        self.recorded_paths = recorded_paths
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
        self.recorded_paths.append(path)
        if callable(self.script):
            outcome = self.script(path, headers or {})
            if isinstance(outcome, BaseException):
                raise outcome
            self._response = outcome
        elif isinstance(self.script, _FakeResponse):
            # Clone the scripted response per connection: a response is consumed
            # once (its read offset advances), and repeated connections (paging)
            # must each see a fresh body.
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


class ScriptedConnections:
    """Connection factory: one connection per call, scripted in order (the last
    script repeats). Records the paths requested across all connections."""

    def __init__(self, scripts: list[Any]) -> None:
        self._scripts = list(scripts)
        self.connections: list[_FakeConn] = []
        self.paths: list[str] = []

    def __call__(self, host: str, port: int, timeout: float) -> _FakeConn:
        index = min(len(self.connections), len(self._scripts) - 1)
        conn = _FakeConn(self._scripts[index], self.paths)
        self.connections.append(conn)
        return conn

    def reset(self) -> None:
        """Restart the script for the next request (fresh request, same failure)."""
        self.connections.clear()
        self.paths.clear()


class _NeverCalledFactory:
    """Factory that must never be called (allowlist / SSM failures)."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, host: str, port: int, timeout: float) -> Any:
        self.calls += 1
        raise AssertionError("no outbound request is allowed on this failure path")


# ===========================================================================
# Response builders
# ===========================================================================


def _product_spec_item(spec_id: str | None = None) -> dict[str, Any]:
    return {
        "id": spec_id or str(uuid.uuid4()),
        "lifecycleStatus": "active",
        "archetype": "pure-service",
        "modifiers": [
            {"modifier": "billingModel", "value": "usage"},
            {"modifier": "quantitySeat", "minimum": 1, "maximum": 10},
            {"modifier": "highAvailability", "value": "no"},
        ],
    }


def _collection_response(
    items: list[dict[str, Any]] | None = None,
    *,
    total: str | None = "1",
    result: str | None = "1",
) -> _FakeResponse:
    body = json.dumps(items if items is not None else [_product_spec_item()]).encode()
    headers: dict[str, str] = {}
    if total is not None:
        headers["X-Total-Count"] = total
    if result is not None:
        headers["X-Result-Count"] = result
    return _FakeResponse(status=200, body=body, headers=headers)


def _single_spec_response() -> _FakeResponse:
    return _FakeResponse(
        status=200,
        body=json.dumps(_product_spec_item()).encode(),
    )


def _archetype_response(code: str = ARCHETYPE_CODE) -> _FakeResponse:
    item = {
        "code": code,
        "status": "active",
        "everyEnvironment": True,
        "applicableModifiers": list(ARCHETYPE_MANAGED_MODIFIERS),
        "ponrMilestone": "Service activated",
    }
    return _FakeResponse(status=200, body=json.dumps([item]).encode())


def _modifiers_response() -> _FakeResponse:
    items = [
        {"code": "siteBound", "status": "active", "valueType": "enumerated", "allowedValues": ["yes", "no"]},
        {"code": "equipmentOwnership", "status": "active", "valueType": "enumerated", "allowedValues": ["rental", "byo", "purchase"]},
        {"code": "delivery", "status": "active", "valueType": "enumerated", "allowedValues": ["onNet", "offNet", "partner", "external"]},
        {"code": "buildRequired", "status": "active", "valueType": "enumerated", "allowedValues": ["yes", "no"]},
        {"code": "billingModel", "status": "active", "valueType": "enumerated", "allowedValues": ["flatRecurring", "tiered", "perSeat", "usage", "oneTime", "milestone"]},
        {"code": "install", "status": "active", "valueType": "enumerated", "allowedValues": ["self", "pro", "takeover", "none"]},
        {"code": "highAvailability", "status": "active", "valueType": "enumerated", "allowedValues": ["yes", "no"]},
        {"code": "quantitySeat", "status": "active", "valueType": "integer", "minimum": 1, "maximum": 10000},
    ]
    return _FakeResponse(status=200, body=json.dumps(items).encode())


def _assert_503_naming(result: Any, peer: str) -> None:
    assert result.status == 503, f"expected 503, got {result.status}: {result.body}"
    assert result.body["reason"] == "UpstreamUnavailable"
    assert peer in result.body["message"].lower(), result.body


def _assert_sc_nothing_written() -> None:
    assert sc.audit_rows() == [], "a fail-closed path writes no audit record"
    assert sc.published_envelopes() == [], "a fail-closed path publishes no event"
    assert sc.reference_dsql().outbox == [], "a fail-closed path writes no outbox row"


def _sc_patch(path: str, body: object, **headers: str) -> Any:
    return sc.call(
        "PATCH",
        path,
        headers=headers or None,
        json_body=body,
        content_type="application/merge-patch+json",
    )


def _pc_managed_declaration() -> list[dict[str, Any]]:
    return [
        {"modifier": "billingModel", "value": "flatRecurring"},
        {"modifier": "buildRequired", "value": "no"},
        {"modifier": "delivery", "value": "onNet"},
        {"modifier": "equipmentOwnership", "value": "rental"},
        {"modifier": "highAvailability", "value": "no"},
        {"modifier": "install", "value": "self"},
        {"modifier": "quantitySeat", "minimum": 1, "maximum": 50},
        {"modifier": "siteBound", "value": "yes"},
    ]


def _pc_pure_declaration() -> list[dict[str, Any]]:
    return [
        {"modifier": "billingModel", "value": "usage"},
        {"modifier": "highAvailability", "value": "no"},
        {"modifier": "quantitySeat", "minimum": 1, "maximum": 10},
    ]


def _pc_create_body() -> dict[str, Any]:
    return {
        "name": "Fail Closed Spec",
        "archetype": ARCHETYPE_CODE,
        "modifiers": _pc_managed_declaration(),
    }


def _pc_count() -> int:
    result = pc.call("GET", f"{PC_SPECS}?limit=1000")
    assert result.status == 200
    return int(result.headers["x-total-count"])


def _pc_audit_total() -> int:
    result = pc.call("GET", f"{PC_AUDIT}?limit=1000")
    assert result.status == 200
    return int(result.headers["x-total-count"])


def _pc_outbox() -> list[dict[str, Any]]:
    return pc.dsql().tables.get("product_catalog_outbox", [])


# ===========================================================================
# Service-catalog guard routes against the real ProductCatalogClient
# ===========================================================================


def _assert_guards_fail_closed(client: ProductCatalogClient) -> None:
    """Every guarded registry route fails closed with 503 naming product-catalog
    and leaves the registry, audit trail, outbox and events untouched."""
    sc.reset_harness()
    sc_deps.set_catalog(client)
    pure_id = IDS["archetype_pure_service"]
    install_id = IDS["modifier_install"]
    before_archetype = sc.call("GET", f"{ARCHETYPES}/{pure_id}").body
    before_modifier = sc.call("GET", f"{MODIFIERS}/{install_id}").body

    requests = [
        ("archetype-retire", f"{ARCHETYPES}/{pure_id}", {"status": "retired"}),
        (
            "archetype-guarded-edit",
            f"{ARCHETYPES}/{pure_id}",
            {"applicableModifiers": ["billingModel", "quantitySeat"]},
        ),
        ("modifier-retire", f"{MODIFIERS}/{install_id}", {"status": "retired"}),
        (
            "modifier-domain-edit",
            f"{MODIFIERS}/{install_id}",
            {"allowedValues": ["self", "pro", "takeover"]},
        ),
    ]
    factory = getattr(client, "_factory", None)
    for label, path, body in requests:
        if factory is not None and hasattr(factory, "reset"):
            factory.reset()
        result = _sc_patch(path, body)
        assert result.status == 503, f"{label}: expected 503, got {result.status}: {result.body}"
        assert result.body["reason"] == "UpstreamUnavailable", label
        assert "product-catalog" in result.body["message"].lower(), label
    assert sc.call("GET", f"{ARCHETYPES}/{pure_id}").body == before_archetype, (
        "the archetype is unchanged"
    )
    assert sc.call("GET", f"{MODIFIERS}/{install_id}").body == before_modifier, (
        "the modifier is unchanged"
    )
    _assert_sc_nothing_written()


def _assert_resolution_fail_closed(client: ProductCatalogClient) -> None:
    sc.reset_harness()
    sc_deps.set_catalog(client)
    version_id = str(uuid.uuid4())
    result = sc.call(
        "GET", f"{RESOLUTION}?productSpecificationVersionId={version_id}"
    )
    assert result.status == 503, f"expected 503, got {result.status}: {result.body}"
    assert result.body["reason"] == "UpstreamUnavailable"
    assert "product-catalog" in result.body["message"].lower()
    _assert_sc_nothing_written()


# --- the failure scripts -----------------------------------------------------


def _raise_timeout_on_connect() -> ScriptedConnections:
    return ScriptedConnections([TimeoutError("connect timed out")])


def _raise_timeout_on_request() -> ScriptedConnections:
    def script(path: str, headers: dict[str, str]) -> Any:
        raise TimeoutError("request timed out")

    return ScriptedConnections([script])


def _raise_transport_error() -> ScriptedConnections:
    def script(path: str, headers: dict[str, str]) -> Any:
        raise OSError("connection reset by peer")

    return ScriptedConnections([script])


def _upstream_status(status: int) -> ScriptedConnections:
    return ScriptedConnections(
        [_FakeResponse(status=status, body=b"UPSTREAM-SECRET-BODY")]
    )


def _upstream_redirect() -> ScriptedConnections:
    return ScriptedConnections(
        [
            _FakeResponse(
                status=302,
                body=b"",
                headers={"Location": "https://internal.example/metadata"},
            )
        ]
    )


def _malformed_json() -> ScriptedConnections:
    return ScriptedConnections([_FakeResponse(status=200, body=b"not-json")])


def _oversize_body() -> ScriptedConnections:
    return ScriptedConnections(
        [_FakeResponse(status=200, body=b'["' + b"x" * 200 + b'"]')]
    )


def _missing_total_header() -> ScriptedConnections:
    return ScriptedConnections([_collection_response(total=None, result="1")])


def _missing_result_header() -> ScriptedConnections:
    return ScriptedConnections([_collection_response(total="1", result=None)])


def _inconsistent_result_count() -> ScriptedConnections:
    return ScriptedConnections([_collection_response(total="1", result="2")])


def _empty_page_with_remaining() -> ScriptedConnections:
    return ScriptedConnections([_collection_response(items=[], total="2", result="0")])


def _inconsistent_total_across_pages() -> ScriptedConnections:
    first = _collection_response(total="2", result="1")
    second = _collection_response(total="3", result="1")
    return ScriptedConnections([first, second])


def _page_cap_not_exhausted() -> ScriptedConnections:
    return ScriptedConnections(
        [_collection_response(items=[_product_spec_item()], total="1000", result="1")]
    )


def _deadline_mid_paging() -> ScriptedConnections:
    return ScriptedConnections(
        [_collection_response(items=[_product_spec_item()], total="3", result="1")]
    )


_GUARD_FAILURE_CASES = [
    pytest.param(_raise_timeout_on_connect, {}, id="timeout-connect"),
    pytest.param(_raise_timeout_on_request, {}, id="timeout-request"),
    pytest.param(_raise_transport_error, {}, id="transport-error"),
    pytest.param(lambda: _upstream_status(500), {}, id="upstream-500"),
    pytest.param(lambda: _upstream_status(503), {}, id="upstream-503"),
    pytest.param(lambda: _upstream_status(401), {}, id="upstream-401"),
    pytest.param(lambda: _upstream_status(403), {}, id="upstream-403"),
    pytest.param(_upstream_redirect, {}, id="redirect-302"),
    pytest.param(_malformed_json, {}, id="malformed-json"),
    pytest.param(_oversize_body, {"max_bytes": 64}, id="oversize"),
    pytest.param(_missing_total_header, {}, id="missing-total-header"),
    pytest.param(_missing_result_header, {}, id="missing-result-header"),
    pytest.param(_inconsistent_result_count, {}, id="inconsistent-result-count"),
    pytest.param(_empty_page_with_remaining, {}, id="empty-page-with-remaining"),
    pytest.param(
        _inconsistent_total_across_pages, {}, id="inconsistent-total-across-pages"
    ),
    pytest.param(_page_cap_not_exhausted, {}, id="page-cap-not-exhausted"),
]


@pytest.mark.parametrize("factory_builder, client_kwargs", _GUARD_FAILURE_CASES)
def test_archetype_registry__guard_routes__product_catalog_failures_503_fail_closed(
    factory_builder: Any, client_kwargs: dict[str, Any]
) -> None:
    """V-3: every guarded registry route fails closed on a product-catalog
    failure (timeout, 5xx, 401/403, redirect, malformed, oversize, paging
    header/budget failures) — 503 naming product-catalog, nothing changed,
    audited or published."""
    factory = factory_builder()
    client = ProductCatalogClient(
        PC_BASE_URL, connection_factory=factory, **client_kwargs
    )
    _assert_guards_fail_closed(client)


def test_archetype_registry__guard_routes__redirect_is_not_followed() -> None:
    """No redirects: a 302 from the peer is a fail-closed 503; the Location
    target is never requested (one connection per guarded route)."""
    factory = _upstream_redirect()
    client = ProductCatalogClient(PC_BASE_URL, connection_factory=factory)
    sc.reset_harness()
    sc_deps.set_catalog(client)
    pure_id = IDS["archetype_pure_service"]
    result = _sc_patch(f"{ARCHETYPES}/{pure_id}", {"status": "retired"})
    _assert_503_naming(result, "product-catalog")
    assert len(factory.connections) == 1, "the redirect must not be followed"
    assert all("internal.example" not in path for path in factory.paths)
    _assert_sc_nothing_written()


def test_archetype_registry__guard_routes__page_cap_is_ten_pages_and_fails_closed() -> None:
    """A guard collection not exhausted within the 10-page budget is 503; the
    client stops at 10 pages (never an unbounded scan)."""
    factory = _page_cap_not_exhausted()
    client = ProductCatalogClient(PC_BASE_URL, connection_factory=factory)
    sc.reset_harness()
    sc_deps.set_catalog(client)
    pure_id = IDS["archetype_pure_service"]
    result = _sc_patch(f"{ARCHETYPES}/{pure_id}", {"status": "retired"})
    _assert_503_naming(result, "product-catalog")
    assert len(factory.connections) == 10, "the page cap is 10"
    _assert_sc_nothing_written()


def test_archetype_registry__guard_routes__deadline_expiry_mid_paging_is_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shared 3 s deadline (shrunk to an injected budget with a fake
    monotonic clock) expiring mid-paging is a fail-closed 503 — no partial
    collection is ever returned."""
    clock_value = {"now": 100.0}

    def fake_monotonic() -> float:
        value = clock_value["now"]
        clock_value["now"] += 0.1
        return value

    monkeypatch.setattr(
        "service_catalog.product_catalog_client.time.monotonic", fake_monotonic
    )
    factory = _deadline_mid_paging()
    client = ProductCatalogClient(
        PC_BASE_URL, connection_factory=factory, total_timeout_s=1.0
    )
    sc.reset_harness()
    sc_deps.set_catalog(client)
    pure_id = IDS["archetype_pure_service"]
    result = _sc_patch(f"{ARCHETYPES}/{pure_id}", {"status": "retired"})
    _assert_503_naming(result, "product-catalog")
    assert len(factory.connections) >= 2, "paging started before the deadline expired"
    assert len(factory.connections) < 10, "the deadline fired before the page cap"
    _assert_sc_nothing_written()


def test_archetype_registry__resolution__product_catalog_failures_503() -> None:
    """V-3: resolution's single forwarded-token GET fails closed on timeout,
    non-200, malformed and oversize responses — 503 naming product-catalog,
    read-only (no event/outbox/audit)."""
    cases = [
        ("timeout", _raise_timeout_on_request(), {}),
        ("upstream-500", _upstream_status(500), {}),
        ("upstream-401", _upstream_status(401), {}),
        ("upstream-403", _upstream_status(403), {}),
        ("malformed", ScriptedConnections([_FakeResponse(body=b"not-json")]), {}),
        (
            "oversize",
            ScriptedConnections([_FakeResponse(body=b"x" * 200)]),
            {"max_bytes": 64},
        ),
    ]
    for label, factory, kwargs in cases:
        client = ProductCatalogClient(PC_BASE_URL, connection_factory=factory, **kwargs)
        _assert_resolution_fail_closed(client)


def test_archetype_registry__resolution__real_client_timeout_503() -> None:
    client = ProductCatalogClient(
        PC_BASE_URL, connection_factory=_raise_timeout_on_connect()
    )
    _assert_resolution_fail_closed(client)


# ===========================================================================
# Product-catalog declaration paths against the real ServiceCatalogClient
# ===========================================================================

_BAD_ENDPOINT_URLS = [
    "http://sc.execute-api.us-east-2.amazonaws.com/tmf-api/serviceCatalogManagement/v5",
    "https://sc.execute-api.us-east-1.amazonaws.com/tmf-api/serviceCatalogManagement/v5",
    "https://sc.execute-api.us-east-2.amazonaws.com:8443/tmf-api/serviceCatalogManagement/v5",
    "https://sc.execute-api.us-east-2.amazonaws.com/tmf-api/serviceCatalogManagement/v4",
    "https://sc.execute-api.us-east-2.amazonaws.com/tmf-api/serviceCatalogManagement/v5/",
    "https://user:pass@sc.execute-api.us-east-2.amazonaws.com/tmf-api/serviceCatalogManagement/v5",
    "https://sc.execute-api.us-east-2.amazonaws.com/tmf-api/serviceCatalogManagement/v5?x=1",
    "https://sc.execute-api.us-east-2.amazonaws.com/tmf-api/serviceCatalogManagement/v5#frag",
]


def _inject_pc_registry(client: ServiceCatalogClient) -> None:
    pc_deps.set_service_catalog_client(client)


def _assert_declaration_create_failed_closed(
    result: Any, *, secrets: tuple[str, ...] = ()
) -> None:
    assert result.status == 503, f"expected 503, got {result.status}: {result.body}"
    assert result.body["reason"] == "UpstreamUnavailable"
    assert "registry" in result.body["message"].lower(), result.body
    blob = json.dumps(result.body)
    for secret in secrets:
        assert secret not in blob, "the upstream body/header must never leak"
    assert _pc_count() == 4, "a failed declaration create stores nothing"
    assert _pc_audit_total() == 0, "no audit record"
    assert _pc_outbox() == [], "no outbox row"
    assert pc.published_envelopes() == []


@pytest.mark.parametrize("bad_url", _BAD_ENDPOINT_URLS, ids=_BAD_ENDPOINT_URLS)
def test_product_catalog__declaration_create__url_outside_allowlist_503_no_call(
    bad_url: str,
) -> None:
    """F-4: a resolved SSM URL outside the pinned allowlist fails closed with
    503 naming the registry; the connection factory is never called and
    nothing is stored."""
    factory = _NeverCalledFactory()
    client = ServiceCatalogClient(
        parameter_resolver=lambda _name: bad_url,
        connection_factory=factory,
    )
    _inject_pc_registry(client)
    result = pc.call(
        "POST",
        PC_SPECS,
        headers={"Idempotency-Key": "pc-bad-url"},
        json_body=_pc_create_body(),
    )
    _assert_declaration_create_failed_closed(result)
    assert factory.calls == 0, "no outbound request before the allowlist passes"


def test_product_catalog__declaration_create__ssm_failure_503_no_call() -> None:
    """SSM get_parameter failure → 503 naming the registry before any outbound
    request."""
    factory = _NeverCalledFactory()

    def failing_resolver(_name: str) -> str:
        raise RuntimeError("ssm unavailable")

    client = ServiceCatalogClient(
        parameter_resolver=failing_resolver, connection_factory=factory
    )
    _inject_pc_registry(client)
    result = pc.call(
        "POST",
        PC_SPECS,
        headers={"Idempotency-Key": "pc-ssm-fail"},
        json_body=_pc_create_body(),
    )
    _assert_declaration_create_failed_closed(result)
    assert factory.calls == 0


def test_product_catalog__declaration_create__ssm_missing_env_503_no_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing SSM parameter name env var → 503 naming the registry before
    any outbound request."""
    monkeypatch.delenv("GALAXY_SERVICE_CATALOG_ENDPOINT_PARAMETER", raising=False)
    factory = _NeverCalledFactory()
    client = ServiceCatalogClient(
        parameter_resolver=lambda _name: SC_BASE_URL, connection_factory=factory
    )
    _inject_pc_registry(client)
    result = pc.call(
        "POST",
        PC_SPECS,
        headers={"Idempotency-Key": "pc-ssm-env-missing"},
        json_body=_pc_create_body(),
    )
    _assert_declaration_create_failed_closed(result)
    assert factory.calls == 0


def test_product_catalog__declaration_create__empty_ssm_value_503_no_call() -> None:
    factory = _NeverCalledFactory()
    client = ServiceCatalogClient(
        parameter_resolver=lambda _name: "   ", connection_factory=factory
    )
    _inject_pc_registry(client)
    result = pc.call(
        "POST",
        PC_SPECS,
        headers={"Idempotency-Key": "pc-ssm-empty"},
        json_body=_pc_create_body(),
    )
    _assert_declaration_create_failed_closed(result)
    assert factory.calls == 0


_PC_CLIENT_FAILURE_CASES = [
    pytest.param(
        lambda: ScriptedConnections([TimeoutError("connect timed out")]), {}, id="timeout"
    ),
    pytest.param(
        lambda: ScriptedConnections([_FakeResponse(status=503, body=b"UPSTREAM-SECRET-BODY")]),
        {},
        id="upstream-5xx",
    ),
    pytest.param(
        lambda: ScriptedConnections([_FakeResponse(status=401, body=b"UPSTREAM-SECRET-BODY")]),
        {},
        id="upstream-401",
    ),
    pytest.param(
        lambda: ScriptedConnections([_FakeResponse(status=403, body=b"UPSTREAM-SECRET-BODY")]),
        {},
        id="upstream-403",
    ),
    pytest.param(
        lambda: ScriptedConnections(
            [
                _FakeResponse(
                    status=302,
                    body=b"",
                    headers={"Location": "https://internal.example/metadata"},
                )
            ]
        ),
        {},
        id="redirect-302",
    ),
    pytest.param(
        lambda: ScriptedConnections([_FakeResponse(status=200, body=b"not-json")]),
        {},
        id="malformed",
    ),
    pytest.param(
        lambda: ScriptedConnections(
            [_FakeResponse(status=200, body=b'["' + b"x" * 200 + b'"]')]
        ),
        {"max_bytes": 64},
        id="oversize",
    ),
    pytest.param(
        lambda: ScriptedConnections(
            [
                _archetype_response(),  # the archetype read succeeds
                _FakeResponse(status=500, body=b"UPSTREAM-SECRET-BODY"),  # modifiers fail
            ]
        ),
        {},
        id="second-call-upstream-500",
    ),
    pytest.param(
        lambda: ScriptedConnections(
            [
                _archetype_response(),
                _FakeResponse(status=200, body=b"not-json"),  # malformed modifiers
            ]
        ),
        {},
        id="second-call-malformed",
    ),
]


@pytest.mark.parametrize("factory_builder, client_kwargs", _PC_CLIENT_FAILURE_CASES)
def test_product_catalog__declaration_create__registry_failures_503_nothing_stored(
    factory_builder: Any, client_kwargs: dict[str, Any]
) -> None:
    """V-3: every registry failure on declaration validation is a 503 naming
    the archetype and modifier registry — no outbound leak, nothing stored,
    no audit, no outbox row or event."""
    factory = factory_builder()
    client = ServiceCatalogClient(
        parameter_resolver=lambda _name: SC_BASE_URL,
        connection_factory=factory,
        **client_kwargs,
    )
    _inject_pc_registry(client)
    result = pc.call(
        "POST",
        PC_SPECS,
        headers={"Idempotency-Key": "pc-registry-fail"},
        json_body=_pc_create_body(),
    )
    _assert_declaration_create_failed_closed(result, secrets=("UPSTREAM-SECRET-BODY",))
    assert not any("internal.example" in path for path in factory.paths)


def test_product_catalog__declaration_create__redirect_not_followed() -> None:
    factory = ScriptedConnections(
        [
            _FakeResponse(
                status=302,
                body=b"",
                headers={"Location": "https://internal.example/metadata"},
            )
        ]
    )
    client = ServiceCatalogClient(
        parameter_resolver=lambda _name: SC_BASE_URL, connection_factory=factory
    )
    _inject_pc_registry(client)
    result = pc.call(
        "POST",
        PC_SPECS,
        headers={"Idempotency-Key": "pc-redirect"},
        json_body=_pc_create_body(),
    )
    _assert_declaration_create_failed_closed(result)
    assert len(factory.connections) == 1, "the 302 is not followed"
    assert not any("internal.example" in path for path in factory.paths)


def test_product_catalog__declaration_create__header_injection_503_no_call() -> None:
    """V-8: a CR/LF/NUL in a forwarded header is refused before any outbound
    request (503 naming the registry, connection factory never called)."""
    factory = _NeverCalledFactory()
    client = ServiceCatalogClient(
        parameter_resolver=lambda _name: SC_BASE_URL, connection_factory=factory
    )
    _inject_pc_registry(client)
    result = pc.call(
        "POST",
        PC_SPECS,
        headers={
            "Idempotency-Key": "pc-header-inject",
            "Authorization": "Bearer good-token\r\nX-Injected: 1",
        },
        json_body=_pc_create_body(),
    )
    _assert_declaration_create_failed_closed(result, secrets=("good-token",))
    assert factory.calls == 0


def test_product_catalog__declaration_create__malformed_archetype_400_before_registry() -> (
    None
):
    """Review-focus item 4: a malformed archetype code is a 400 naming
    ``archetype`` before any registry call (the connection factory is never
    called and nothing is stored)."""
    factory = _NeverCalledFactory()
    client = ServiceCatalogClient(
        parameter_resolver=lambda _name: SC_BASE_URL, connection_factory=factory
    )
    _inject_pc_registry(client)
    before = _pc_count()
    for bad_code in (
        "Managed-Hardware-Service",
        "managed_hardware",
        "1managed",
        "a" * 65,
    ):
        result = pc.call(
            "POST",
            PC_SPECS,
            headers={"Idempotency-Key": f"pc-bad-code-{bad_code[:8]}"},
            json_body={
                "name": "Bad Archetype Code",
                "archetype": bad_code,
                "modifiers": _pc_managed_declaration(),
            },
        )
        assert result.status == 400, result.body
        assert result.body["reason"] == "InvalidInput"
        assert "archetype" in result.body["message"].lower()
        assert _pc_count() == before
    assert factory.calls == 0, "no registry call before the code pattern is checked"


def test_product_catalog__declaration_patch__registry_failure_503_unchanged() -> None:
    """A draft declaration patch fails closed with the real client (registry
    503): stored declaration unchanged, no audit record, no outbox row."""
    created = pc.call(
        "POST",
        PC_SPECS,
        headers={"Idempotency-Key": "pc-patch-outage-create"},
        json_body=_pc_create_body(),
    )
    assert created.status == 201, created.body
    spec_id = created.body["id"]
    before = pc.call("GET", f"{PC_SPECS}/{spec_id}").body
    audit_before = _pc_audit_total()
    factory = ScriptedConnections(
        [_FakeResponse(status=503, body=b"UPSTREAM-SECRET-BODY")]
    )
    client = ServiceCatalogClient(
        parameter_resolver=lambda _name: SC_BASE_URL, connection_factory=factory
    )
    _inject_pc_registry(client)
    refused = pc.call(
        "PATCH",
        f"{PC_SPECS}/{spec_id}",
        json_body={
            "modifiers": [
                {"modifier": "install", "value": "pro"}
                if item["modifier"] == "install"
                else item
                for item in _pc_managed_declaration()
            ]
        },
        content_type="application/merge-patch+json",
    )
    assert refused.status == 503, refused.body
    assert refused.body["reason"] == "UpstreamUnavailable"
    assert "registry" in refused.body["message"].lower()
    assert "UPSTREAM-SECRET-BODY" not in json.dumps(refused.body)
    after = pc.call("GET", f"{PC_SPECS}/{spec_id}").body
    assert after["modifiers"] == before["modifiers"]
    assert _pc_audit_total() == audit_before
    assert _pc_outbox() == []


def test_product_catalog__declaration_transition__registry_failure_503_no_event() -> (
    None
):
    """A transition to ``active`` fails closed with the real client (registry
    503): state stays ``test``, no event, no audit, no outbox row."""
    spec_id = str(pc.SPEC_TEST_ID)
    events_before = len(pc.published_envelopes())
    audit_before = _pc_audit_total()
    factory = ScriptedConnections([TimeoutError("timed out")])
    client = ServiceCatalogClient(
        parameter_resolver=lambda _name: SC_BASE_URL, connection_factory=factory
    )
    _inject_pc_registry(client)
    refused = pc.call(
        "PATCH",
        f"{PC_SPECS}/{spec_id}",
        json_body={"lifecycleStatus": "active"},
        content_type="application/merge-patch+json",
    )
    assert refused.status == 503, refused.body
    assert refused.body["reason"] == "UpstreamUnavailable"
    assert "registry" in refused.body["message"].lower()
    assert pc.call("GET", f"{PC_SPECS}/{spec_id}").body["lifecycleStatus"] == "test"
    assert len(pc.published_envelopes()) == events_before
    assert _pc_outbox() == []
    assert _pc_audit_total() == audit_before


def _seed_test_predecessor(family_key: str, family_name: str, declaration: dict[str, Any]) -> str:
    predecessor_id = "6b1c2d3e-0000-4000-8000-00000000b0aa"
    pc.dsql().seed(
        "product_specification",
        [
            {
                "id": predecessor_id,
                "family_key": family_key,
                "family_name": family_name,
                "version_number": 1,
                "name": family_name,
                "description": "Test predecessor.",
                "lifecycle_status": "active",
                "environment": "test",
                "archetype_code": declaration["archetype"],
                "modifiers": declaration["modifiers"],
                "created_at": datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC),
                "updated_at": datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC),
            }
        ],
    )
    return predecessor_id


def test_product_catalog__promotion_rollback__registry_failure_503_unchanged() -> (
    None
):
    """A rollback with the real failing client is 503 naming the registry;
    promotion stays ``promoted``, the rollback point stays ``retired``, the
    promoted version stays ``active`` and no event is published."""
    _seed_test_predecessor(
        "ott-security-dia-bundle",
        "OTT Security + DIA Bundle",
        {"archetype": "pure-service", "modifiers": _pc_pure_declaration()},
    )
    created = pc.call(
        "POST",
        PC_PROMOTIONS,
        headers={"Idempotency-Key": "pc-promo-approve-fc"},
        json_body={
            "sourceVersionId": str(pc.SPEC_ACTIVE_ID),
            "targetEnvironment": "test",
            "reason": "rollback fail-closed check",
        },
    )
    assert created.status == 201, created.body
    request_id = created.body["id"]
    sc.set_caller(Caller(kind="user", subject="admin-fc", roles=("admin",)))
    approved = pc.call(
        "POST",
        f"{PC_PROMOTIONS}/{request_id}/approve",
        headers={"Idempotency-Key": "pc-promo-approve-fc-1"},
    )
    sc.set_caller(sc.SERVICE_DESIGNER_CALLER)
    assert approved.status == 200, approved.body
    applied_id = approved.body["appliedVersionId"]
    rollback_point_id = approved.body["rollbackPointVersionId"]
    events_before = len(pc.published_envelopes())
    outbox_before = len(_pc_outbox())

    factory = ScriptedConnections([_FakeResponse(status=502, body=b"UPSTREAM-SECRET-BODY")])
    client = ServiceCatalogClient(
        parameter_resolver=lambda _name: SC_BASE_URL, connection_factory=factory
    )
    _inject_pc_registry(client)
    refused = pc.call(
        "POST",
        f"{PC_PROMOTIONS}/{request_id}/rollback",
        headers={"Idempotency-Key": "pc-rollback-fc"},
        json_body={"reason": "restore previous"},
    )
    assert refused.status == 503, refused.body
    assert refused.body["reason"] == "UpstreamUnavailable"
    assert "registry" in refused.body["message"].lower()
    assert "UPSTREAM-SECRET-BODY" not in json.dumps(refused.body)
    assert pc.call("GET", f"{PC_PROMOTIONS}/{request_id}").body["state"] == "promoted"
    assert pc.call("GET", f"{PC_SPECS}/{rollback_point_id}").body["lifecycleStatus"] == "retired"
    assert pc.call("GET", f"{PC_SPECS}/{applied_id}").body["lifecycleStatus"] == "active"
    assert len(pc.published_envelopes()) == events_before
    assert len(_pc_outbox()) == outbox_before, "a failed rollback writes no outbox row"


# ===========================================================================
# OCC retry exhaustion → 503 with no outbox row
# ===========================================================================


def test_archetype_registry__occ_exhaustion__503_with_no_outbox_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A DSQL serialization conflict on every attempt (SQLSTATE 40001) exhausts
    the bounded retry → 503 ServiceUnavailable; the transaction body never runs,
    so nothing is stored, audited, written to the outbox or published."""
    monkeypatch.setenv("GALAXY_OCC_BASE_DELAY_MS", "0")
    monkeypatch.setenv("GALAXY_OCC_MAX_DELAY_MS", "0")

    class _SerializationConflict(Exception):
        sqlstate = "40001"

    class _ConflictTransaction:
        def __enter__(self) -> Any:
            raise _SerializationConflict()

        def __exit__(self, *args: Any) -> bool:
            return False

    class _ConflictConnection:
        def transaction(self) -> _ConflictTransaction:
            return _ConflictTransaction()

        def execute(self, sql: str, params: Any = None) -> Any:
            raise AssertionError("the transaction body must not run")

    class _ConflictProvider:
        def connect(self) -> _ConflictConnection:
            return _ConflictConnection()

    # An M2M client principal skips the Cedar assigned-customers directory read,
    # so the first OCC-wrapped transaction is the registry write itself.
    original_provider = sc_deps.get_provider()
    assert original_provider is not None
    original_db = original_provider.db  # type: ignore[attr-defined]
    install_id = IDS["modifier_install"]
    before = sc.call("GET", f"{MODIFIERS}/{install_id}").body
    sc.set_caller(Caller(kind="client", subject="occ-client", roles=()))
    sc_deps.set_provider(_ConflictProvider())
    result = _sc_patch(f"{MODIFIERS}/{install_id}", {"name": "Conflict Name"})
    assert result.status == 503, result.body
    assert result.body["reason"] == "ServiceUnavailable"
    # Restore the real provider to inspect state.
    sc_deps.set_provider(original_provider)
    assert sc.call("GET", f"{MODIFIERS}/{install_id}").body == before, (
        "nothing is stored on an exhausted write"
    )
    assert sc.published_envelopes() == []
    assert original_db.reference.outbox == []
    assert original_db.audit_rows == []


# ===========================================================================
# V-4 / R-3 legacy-row contract (pinned here per task 8.2)
# ===========================================================================


def test_legacy_row__active_version_without_declaration_reads_without_one() -> None:
    """V-4/R-3: a pre-change active product specification version (no
    declaration) reads with 200 and no ``archetype``/``modifiers`` keys."""
    legacy_id = pc.seed_legacy_spec()
    read = pc.call("GET", f"{PC_SPECS}/{legacy_id}")
    assert read.status == 200, read.body
    assert read.body["lifecycleStatus"] == "active"
    assert "archetype" not in read.body
    assert "modifiers" not in read.body


def test_legacy_row__registry_guards_ignore_a_declaration_less_active_row() -> None:
    """V-4/R-3: the registry guards consider only declared active rows; a
    legacy active row is ignored (retirement and domain edit succeed)."""
    legacy_id = str(uuid.uuid4())
    sc.set_product(
        ProductSpecView(id=legacy_id, lifecycle_status="active", archetype=None)
    )
    pure_id = IDS["archetype_pure_service"]
    retired = _sc_patch(f"{ARCHETYPES}/{pure_id}", {"status": "retired"})
    assert retired.status == 200, retired.body
    install_id = IDS["modifier_install"]
    edited = _sc_patch(
        f"{MODIFIERS}/{install_id}", {"allowedValues": ["self", "pro", "takeover"]}
    )
    assert edited.status == 200, edited.body
