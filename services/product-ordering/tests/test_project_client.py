"""Unit tests for :mod:`product_ordering.project_client` (task 3.2).

Covers the bounded synchronous M2M read of project-management's
``GET /tmf-api/projectManagement/v5/customerProject/{id}/releaseView``
(design › Integration; design › Configuration — SSM config seam; ADR-0045
revision; threat-model S2/D1/I2):

- the stub transport returns the recorded release-view fixture and the client
  parses it into the contract's ``ProjectReleaseView`` shape (one bounded call);
- the base URL is resolved **at invocation** from
  ``PROJECT_MANAGEMENT_BASE_URL_PARAM`` via the Parameters mechanism (the SSM
  parameter value is the project-management API endpoint; the base URL is
  cached per execution environment, the response is never cached) — no
  request- or event-derived URL, no ``href`` fetch;
- a missing / unreadable / invalid SSM parameter maps to
  ``503 ProjectManagementUnavailable`` (fail closed, nothing stored, not
  cached — an idempotent retry re-reads and succeeds);
- every transport outage shape (connection error, timeout, 5xx, 3xx, 401/403,
  any other unexpected status, malformed JSON/schema, token-provider failure)
  maps to ``503 ProjectManagementUnavailable`` — fail closed, one call, no
  retries in the request path;
- a project-management ``404`` for the named project is a **permanent**
  validation failure → ``400 InvalidReference`` (never a retry, never a 503);
- no M2M token or secret appears in logs, exceptions or the returned payload;
  the component's delivered M2M provider/secret is reused (no new secret).
"""

from __future__ import annotations

import http.server
import inspect
import json
import logging
import threading
import time
import uuid
from typing import Any

import pytest
from botocore.exceptions import ClientError
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from product_ordering import config, project_client

ENDPOINT = "https://project-management.example.com"
BASE = f"{ENDPOINT}/tmf-api/projectManagement/v5"
PARAM_NAME = "/galaxy/dev/project-management/api-endpoint"
PROJECT_ID = "b1c2d3e4-0000-4000-8000-000000000001"
ORDER_ID = "a1b2c3d4-0000-4000-8000-000000000009"
TOKEN = "sentinel-m2m-token-value"
SECRET = "sentinel-m2m-secret-value"


def _fixture(customer_project_id: str = PROJECT_ID) -> dict[str, Any]:
    """The recorded release-view fixture (contract › getProjectReleaseView)."""
    return {
        "customerProjectId": customer_project_id,
        "customerExternalId": "ext-cust-9",
        "state": "active",
        "sites": [
            {
                "siteId": "c2d3e4f5-0000-4000-8000-000000000001",
                "siteCode": "site-a",
                "siteName": "Site A",
                "releaseState": "released",
                "changePath": "inFlightChange",
                "rolloutGroupId": "d4e5f6a7-0000-4000-8000-000000000001",
                "releaseId": "e5f6a7b8-0000-4000-8000-000000000001",
            },
            {
                "siteId": "c3d4e5f6-0000-4000-8000-000000000002",
                "siteCode": "site-b",
                "siteName": "Site B",
                "releaseState": "unreleased",
                "changePath": "inPlace",
                "rolloutGroupId": "d4e5f6a7-0000-4000-8000-000000000001",
                "releaseId": None,
            },
        ],
    }


class FakeSSM:
    """In-memory SSM parameter store: records ``get_parameter`` calls and can
    inject faults or malformed responses (the Parameters-mechanism stub)."""

    def __init__(
        self,
        *,
        value: Any = ENDPOINT,
        response: Any = None,
        raises: Exception | None = None,
    ) -> None:
        self.value = value
        self.response = response
        self.raises = raises
        self.calls: list[dict[str, Any]] = []

    def get_parameter(self, *, Name: str) -> dict[str, Any]:
        self.calls.append({"Name": Name})
        if self.raises is not None:
            raise self.raises
        if self.response is not None:
            return self.response
        return {"Parameter": {"Name": Name, "Type": "String", "Value": self.value}}


class FakeTransport:
    """Scripted transport: a queue of (status, body) answers or exceptions."""

    def __init__(self, answers: list[Any]) -> None:
        self.answers = list(answers)
        self.calls: list[dict[str, Any]] = []

    def get(self, *, url: str, headers: dict[str, str]) -> tuple[int, bytes]:
        self.calls.append({"url": url, "headers": headers})
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        status, body = answer
        return status, body if isinstance(body, bytes) else json.dumps(body).encode()


class FaultInjectingTransport:
    """A stub that injects one fault shape on every call."""

    def __init__(
        self,
        *,
        status: int | None = None,
        body: bytes = b"",
        raises: Exception | None = None,
    ) -> None:
        self.status = status
        self.body = body
        self.raises = raises
        self.calls: list[dict[str, Any]] = []

    def get(self, *, url: str, headers: dict[str, str]) -> tuple[int, bytes]:
        self.calls.append({"url": url, "headers": headers})
        if self.raises is not None:
            raise self.raises
        assert self.status is not None
        return self.status, self.body


def _client(
    transport: Any,
    *,
    ssm: Any | None = None,
    parameter_name: str | None = PARAM_NAME,
) -> project_client.ProjectClient:
    return project_client.ProjectClient(
        parameter_name=parameter_name,
        token_provider=lambda: TOKEN,
        transport=transport,
        ssm_client=ssm if ssm is not None else FakeSSM(value=ENDPOINT),
    )


# --------------------------------------------------------------------------
# Base URL resolved from the SSM config seam at invocation
# --------------------------------------------------------------------------


def test_resolves_the_base_url_from_the_ssm_parameter_at_invocation() -> None:
    ssm = FakeSSM(value=ENDPOINT)
    transport = FakeTransport([(200, _fixture())])
    view = _client(transport, ssm=ssm).get_release_view(PROJECT_ID)
    assert view.customerProjectId == PROJECT_ID
    assert ssm.calls == [{"Name": PARAM_NAME}]
    assert transport.calls[0]["url"] == (
        f"{BASE}/customerProject/{PROJECT_ID}/releaseView"
    )


def test_parameter_value_carrying_the_contract_base_path_is_accepted() -> None:
    for value in (BASE, f"{BASE}/"):
        transport = FakeTransport([(200, _fixture())])
        _client(transport, ssm=FakeSSM(value=value)).get_release_view(PROJECT_ID)
        assert transport.calls[0]["url"] == (
            f"{BASE}/customerProject/{PROJECT_ID}/releaseView"
        )


def test_base_url_is_cached_per_execution_environment_and_response_never_cached() -> (
    None
):
    """The base URL is resolved once per execution environment (the client
    instance); the release-view response is read fresh on every call."""
    ssm = FakeSSM(value=ENDPOINT)
    second_fixture = _fixture()
    second_fixture["sites"][1]["releaseState"] = "released"
    second_fixture["sites"][1]["changePath"] = "inFlightChange"
    transport = FakeTransport([(200, _fixture()), (200, second_fixture)])
    client = _client(transport, ssm=ssm)
    first = client.get_release_view(PROJECT_ID)
    second = client.get_release_view(PROJECT_ID)
    assert len(ssm.calls) == 1, "the base URL is cached per execution environment"
    assert len(transport.calls) == 2, "the release-view response is never cached"
    assert first.sites[1].releaseState == "unreleased"
    assert second.sites[1].releaseState == "released"


def test_cached_base_url_is_reused_within_an_execution_environment() -> None:
    ssm = FakeSSM(value=ENDPOINT)
    transport = FakeTransport([(200, _fixture()), (200, _fixture())])
    client = _client(transport, ssm=ssm)
    client.get_release_view(PROJECT_ID)
    # A later parameter change is not observed within the same environment.
    ssm.value = "https://other.example.com"
    client.get_release_view(PROJECT_ID)
    assert len(ssm.calls) == 1
    assert transport.calls[1]["url"] == (
        f"{BASE}/customerProject/{PROJECT_ID}/releaseView"
    )


def test_a_new_execution_environment_resolves_the_parameter_again() -> None:
    ssm = FakeSSM(value=ENDPOINT)
    _client(FakeTransport([(200, _fixture())]), ssm=ssm).get_release_view(PROJECT_ID)
    ssm.value = "https://other.example.com"
    transport = FakeTransport([(200, _fixture())])
    _client(transport, ssm=ssm).get_release_view(PROJECT_ID)
    assert len(ssm.calls) == 2
    assert transport.calls[0]["url"] == (
        f"https://other.example.com/tmf-api/projectManagement/v5/"
        f"customerProject/{PROJECT_ID}/releaseView"
    )


def test_base_url_param_is_read_from_config_at_invocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PROJECT_MANAGEMENT_BASE_URL_PARAM", PARAM_NAME)
    ssm = FakeSSM(value=ENDPOINT)
    transport = FakeTransport([(200, _fixture())])
    client = project_client.ProjectClient(
        token_provider=lambda: TOKEN,
        transport=transport,
        ssm_client=ssm,
    )
    client.get_release_view(PROJECT_ID)
    assert ssm.calls == [{"Name": PARAM_NAME}]


def test_base_url_param_comes_only_from_project_management_base_url_param(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PROJECT_MANAGEMENT_BASE_URL_PARAM", PARAM_NAME)
    monkeypatch.setenv("PROJECT_MANAGEMENT_BASE_URL", ENDPOINT)
    monkeypatch.setenv("PROJECT_MANAGEMENT_API_URL", ENDPOINT)
    assert config.project_management_base_url_param() == PARAM_NAME
    monkeypatch.delenv("PROJECT_MANAGEMENT_BASE_URL_PARAM")
    assert config.project_management_base_url_param() == ""


def test_client_reads_no_url_from_the_environment_or_the_caller() -> None:
    """A grep-style guard: the client has no environment seam (config.py is
    the single one), no caller-supplied base URL, and its read takes no
    URL/href parameter — no request- or event-derived URL, no SSRF surface."""
    source = inspect.getsource(project_client)
    assert "os.environ" not in source, "config.py is the single environment seam"
    init_params = inspect.signature(project_client.ProjectClient.__init__).parameters
    assert "base_url" not in init_params
    parameters = inspect.signature(
        project_client.ProjectClient.get_release_view
    ).parameters
    assert set(parameters) == {"self", "project_id", "correlation_id"}
    assert "url" not in parameters
    assert "href" not in parameters


def test_default_ssm_client_is_created_lazily(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import boto3

    created: list[dict[str, Any]] = []

    def fake_client(service_name: str, **kwargs: Any) -> Any:
        created.append({"service": service_name, **kwargs})
        return FakeSSM(value=ENDPOINT)

    monkeypatch.setattr(boto3, "client", fake_client)
    transport = FakeTransport([(200, _fixture())])
    client = project_client.ProjectClient(
        parameter_name=PARAM_NAME,
        token_provider=lambda: TOKEN,
        transport=transport,
    )
    assert created == [], "the SSM client is not created at construction"
    client.get_release_view(PROJECT_ID)
    assert created == [{"service": "ssm", "region_name": "us-east-2"}]


# --------------------------------------------------------------------------
# Missing / unreadable / invalid SSM parameter -> 503 fail closed
# --------------------------------------------------------------------------


def test_missing_parameter_name_fails_closed_with_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PROJECT_MANAGEMENT_BASE_URL_PARAM", raising=False)
    ssm = FakeSSM(value=ENDPOINT)
    transport = FakeTransport([])
    client = _client(transport, ssm=ssm, parameter_name=None)
    with pytest.raises(TmfApiError) as excinfo:
        client.get_release_view(PROJECT_ID)
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "ProjectManagementUnavailable"
    assert ssm.calls == []
    assert transport.calls == []


@pytest.mark.parametrize(
    "error",
    [
        ClientError(
            {"Error": {"Code": "ParameterNotFound", "Message": "missing"}},
            "GetParameter",
        ),
        ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": "denied"}},
            "GetParameter",
        ),
        TimeoutError(),
        OSError("ssm unreachable"),
    ],
)
def test_unreadable_parameter_fails_closed_with_503(error: Exception) -> None:
    ssm = FakeSSM(raises=error)
    transport = FakeTransport([])
    with pytest.raises(TmfApiError) as excinfo:
        _client(transport, ssm=ssm).get_release_view(PROJECT_ID)
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "ProjectManagementUnavailable"
    assert len(ssm.calls) == 1
    assert transport.calls == [], "no project-management call on a parameter fault"


@pytest.mark.parametrize(
    "response",
    [
        {},
        {"Parameter": {}},
        {"Parameter": {"Value": None}},
        {"Parameter": {"Value": 42}},
        {"Parameter": {"Value": ""}},
    ],
)
def test_malformed_parameter_response_fails_closed_with_503(
    response: dict[str, Any],
) -> None:
    ssm = FakeSSM(response=response)
    transport = FakeTransport([])
    with pytest.raises(TmfApiError) as excinfo:
        _client(transport, ssm=ssm).get_release_view(PROJECT_ID)
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "ProjectManagementUnavailable"
    assert len(ssm.calls) == 1
    assert transport.calls == []


@pytest.mark.parametrize(
    "value",
    [
        "",
        "   ",
        "not-a-url",
        "ftp://pm.example.com",
        "https://pm.example.com/other/path",
        "https://pm.example.com?x=1",
        "https://pm.example.com#frag",
        "https://user:pass@pm.example.com",
        "https://pm.example.com:notaport",
        "/relative",
        "http://",
    ],
)
def test_invalid_parameter_value_fails_closed_with_503(value: str) -> None:
    ssm = FakeSSM(value=value)
    transport = FakeTransport([])
    with pytest.raises(TmfApiError) as excinfo:
        _client(transport, ssm=ssm).get_release_view(PROJECT_ID)
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "ProjectManagementUnavailable"
    assert len(ssm.calls) == 1
    assert transport.calls == [], "an invalid base URL is never fetched"
    if value.strip():
        assert value not in (excinfo.value.message or "")


def test_failed_parameter_read_is_not_cached_and_an_idempotent_retry_succeeds() -> None:
    """A read failure is not cached: a retry under the same request re-reads
    the parameter and proceeds once it is readable (fail closed)."""
    ssm = FakeSSM(raises=OSError("unavailable"))
    transport = FakeTransport([(200, _fixture())])
    client = _client(transport, ssm=ssm)
    with pytest.raises(TmfApiError) as excinfo:
        client.get_release_view(PROJECT_ID)
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert len(ssm.calls) == 1
    assert transport.calls == []
    ssm.raises = None
    view = client.get_release_view(PROJECT_ID)
    assert view.customerProjectId == PROJECT_ID
    assert len(ssm.calls) == 2
    assert len(transport.calls) == 1


def test_invalid_parameter_value_is_not_cached_so_a_corrected_value_is_read() -> None:
    ssm = FakeSSM(value="not-a-url")
    transport = FakeTransport([(200, _fixture())])
    client = _client(transport, ssm=ssm)
    with pytest.raises(TmfApiError):
        client.get_release_view(PROJECT_ID)
    ssm.value = ENDPOINT
    view = client.get_release_view(PROJECT_ID)
    assert view.customerProjectId == PROJECT_ID
    assert len(ssm.calls) == 2
    assert len(transport.calls) == 1


# --------------------------------------------------------------------------
# Happy path — the recorded fixture, one bounded call, no cache
# --------------------------------------------------------------------------


def test_returns_the_recorded_release_view_fixture() -> None:
    transport = FakeTransport([(200, _fixture())])
    view = _client(transport).get_release_view(PROJECT_ID)
    assert view.customerProjectId == PROJECT_ID
    assert view.customerExternalId == "ext-cust-9"
    assert view.state == "active"
    assert [site.siteCode for site in view.sites] == ["site-a", "site-b"]
    first, second = view.sites
    assert first.siteId == "c2d3e4f5-0000-4000-8000-000000000001"
    assert first.siteName == "Site A"
    assert first.releaseState == "released"
    assert first.changePath == "inFlightChange"
    assert first.rolloutGroupId == "d4e5f6a7-0000-4000-8000-000000000001"
    assert first.releaseId == "e5f6a7b8-0000-4000-8000-000000000001"
    assert second.releaseState == "unreleased"
    assert second.changePath == "inPlace"
    assert second.releaseId is None
    assert len(transport.calls) == 1, "one bounded call per intake"


def test_builds_the_release_view_url_and_sends_the_m2m_bearer() -> None:
    transport = FakeTransport([(200, _fixture())])
    _client(transport).get_release_view(PROJECT_ID)
    assert len(transport.calls) == 1
    assert transport.calls[0]["url"] == (
        f"{BASE}/customerProject/{PROJECT_ID}/releaseView"
    )
    assert transport.calls[0]["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert transport.calls[0]["headers"]["Accept"] == "application/json"


def test_release_state_is_read_fresh_on_every_call() -> None:
    """No cache: a second read performs a second GET (site release state is
    read fresh — ADR-0045)."""
    transport = FakeTransport([(200, _fixture()), (200, _fixture())])
    client = _client(transport)
    client.get_release_view(PROJECT_ID)
    client.get_release_view(PROJECT_ID)
    assert len(transport.calls) == 2


def test_project_id_is_canonicalised_in_the_url() -> None:
    upper = "B1C2D3E4-0000-4000-8000-000000000001"
    canonical = str(uuid.UUID(upper))
    transport = FakeTransport([(200, _fixture(canonical))])
    view = _client(transport).get_release_view(upper)
    assert transport.calls[0]["url"] == (
        f"{BASE}/customerProject/{canonical}/releaseView"
    )
    assert view.customerProjectId == canonical


def test_correlation_id_is_propagated_on_the_read() -> None:
    transport = FakeTransport([(200, _fixture())])
    _client(transport).get_release_view(PROJECT_ID, correlation_id="corr-42")
    assert transport.calls[0]["headers"]["X-Correlation-Id"] == "corr-42"


def test_no_correlation_id_header_when_absent() -> None:
    transport = FakeTransport([(200, _fixture())])
    _client(transport).get_release_view(PROJECT_ID)
    assert "X-Correlation-Id" not in transport.calls[0]["headers"]


def test_stub_satisfies_the_project_transport_protocol() -> None:
    assert isinstance(FakeTransport([]), project_client.ProjectTransport)


# --------------------------------------------------------------------------
# Order-scoped read — the authoritative umbrella→project linkage (F-01/F-02)
# --------------------------------------------------------------------------


def test_order_scoped_read_returns_the_linked_projects_release_view() -> None:
    """``GET /order/{orderId}/releaseView`` returns the project-management
    resolved linked project's release view (the view's project id is the
    linked project, not the order id)."""
    transport = FakeTransport([(200, _fixture())])
    view = _client(transport).get_release_view_for_order(ORDER_ID)
    assert view.customerProjectId == PROJECT_ID
    assert view.customerExternalId == "ext-cust-9"
    assert [site.siteCode for site in view.sites] == ["site-a", "site-b"]
    assert len(transport.calls) == 1, "one bounded call per read"


def test_order_scoped_read_builds_the_order_release_view_url_and_sends_bearer() -> None:
    transport = FakeTransport([(200, _fixture())])
    _client(transport).get_release_view_for_order(ORDER_ID, correlation_id="corr-9")
    assert len(transport.calls) == 1
    assert transport.calls[0]["url"] == f"{BASE}/order/{ORDER_ID}/releaseView"
    assert transport.calls[0]["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert transport.calls[0]["headers"]["Accept"] == "application/json"
    assert transport.calls[0]["headers"]["X-Correlation-Id"] == "corr-9"


def test_order_scoped_order_id_is_canonicalised_in_the_url() -> None:
    upper = "A1B2C3D4-0000-4000-8000-000000000009"
    canonical = str(uuid.UUID(upper))
    transport = FakeTransport([(200, _fixture())])
    _client(transport).get_release_view_for_order(upper)
    assert transport.calls[0]["url"] == f"{BASE}/order/{canonical}/releaseView"


def test_order_scoped_404_maps_to_retryable_503_project_management_unavailable() -> (
    None
):
    """An order-scoped 404 (the umbrella order is not yet linked to a project —
    an order-feed projection lag) is ``503 ProjectManagementUnavailable``, not
    the project-scoped permanent 400: the caller retries under the same key."""
    transport = FaultInjectingTransport(
        status=404, body=b'{"code":"404","reason":"NotFound"}'
    )
    with pytest.raises(TmfApiError) as excinfo:
        _client(transport).get_release_view_for_order(ORDER_ID)
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "ProjectManagementUnavailable"
    assert len(transport.calls) == 1, "no retries in the request path"


def test_order_scoped_malformed_order_id_fails_closed_503_without_a_request() -> None:
    ssm = FakeSSM(value=ENDPOINT)
    transport = FakeTransport([])
    with pytest.raises(TmfApiError) as excinfo:
        _client(transport, ssm=ssm).get_release_view_for_order("../order/other")
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "ProjectManagementUnavailable"
    assert transport.calls == [], "no request is made for a malformed order id"
    assert ssm.calls == [], "no parameter read is made for a malformed order id"


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        json.dumps({k: v for k, v in _fixture().items() if k != "sites"}).encode(),
        json.dumps({**_fixture(), "customerProjectId": "not-a-uuid"}).encode(),
    ],
)
def test_order_scoped_malformed_release_view_maps_to_503(body: bytes) -> None:
    transport = FaultInjectingTransport(status=200, body=body)
    with pytest.raises(TmfApiError) as excinfo:
        _client(transport).get_release_view_for_order(ORDER_ID)
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "ProjectManagementUnavailable"


@pytest.mark.parametrize("status", [500, 502, 503, 301, 401, 403, 429])
def test_order_scoped_unexpected_status_maps_to_503(status: int) -> None:
    transport = FaultInjectingTransport(status=status, body=b'{"reason":"boom"}')
    with pytest.raises(TmfApiError) as excinfo:
        _client(transport).get_release_view_for_order(ORDER_ID)
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "ProjectManagementUnavailable"
    assert len(transport.calls) == 1


# --------------------------------------------------------------------------
# 404 → permanent 400 InvalidReference (never a retry, never a 503)
# --------------------------------------------------------------------------


def test_upstream_404_is_a_permanent_400_invalid_reference() -> None:
    transport = FaultInjectingTransport(
        status=404, body=b'{"code":"404","reason":"NotFound"}'
    )
    with pytest.raises(TmfApiError) as excinfo:
        _client(transport).get_release_view(PROJECT_ID)
    assert excinfo.value.kind is TmfErrorKind.VALIDATION  # 400
    assert excinfo.value.kind.value in (400, 409)
    assert excinfo.value.reason == "InvalidReference"
    assert PROJECT_ID in (excinfo.value.message or "")
    assert len(transport.calls) == 1, "a 404 is never retried"


def test_malformed_project_id_is_400_invalid_reference_without_a_request() -> None:
    ssm = FakeSSM(value=ENDPOINT)
    transport = FakeTransport([])
    with pytest.raises(TmfApiError) as excinfo:
        _client(transport, ssm=ssm).get_release_view("../../customerProject/other")
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert excinfo.value.reason == "InvalidReference"
    assert "../../customerProject/other" in (excinfo.value.message or "")
    assert transport.calls == [], "no request is made for a malformed reference"
    assert ssm.calls == [], "no parameter read is made for a malformed reference"


# --------------------------------------------------------------------------
# 503 ProjectManagementUnavailable — every outage shape, no retries
# --------------------------------------------------------------------------


@pytest.mark.parametrize("status", [500, 502, 503, 504, 301, 302, 401, 403, 429, 418])
def test_unexpected_status_maps_to_503_project_management_unavailable(
    status: int,
) -> None:
    transport = FaultInjectingTransport(status=status, body=b'{"reason":"boom"}')
    with pytest.raises(TmfApiError) as excinfo:
        _client(transport).get_release_view(PROJECT_ID)
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "ProjectManagementUnavailable"
    assert len(transport.calls) == 1, "no retries in the request path"
    assert "boom" not in (excinfo.value.message or "")


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError(),
        ConnectionError("connection refused"),
        ConnectionResetError(),
        OSError("dns failure"),
    ],
)
def test_transport_failure_maps_to_503_project_management_unavailable(
    error: Exception,
) -> None:
    transport = FaultInjectingTransport(raises=error)
    with pytest.raises(TmfApiError) as excinfo:
        _client(transport).get_release_view(PROJECT_ID)
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "ProjectManagementUnavailable"
    if str(error):
        assert str(error) not in (excinfo.value.message or "")
    assert len(transport.calls) == 1, "no retries in the request path"


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        b'"a string"',
        b"",
        json.dumps({k: v for k, v in _fixture().items() if k != "sites"}).encode(),
        json.dumps({**_fixture(), "state": "pending"}).encode(),
        json.dumps({**_fixture(), "customerExternalId": ""}).encode(),
        json.dumps(
            {
                **_fixture(),
                "sites": [
                    {
                        "siteCode": "site-a",
                        "releaseState": "pending",
                        "changePath": "inPlace",
                    }
                ],
            }
        ).encode(),
        json.dumps(
            {
                **_fixture(),
                "sites": [
                    {
                        "siteCode": "site-a",
                        "releaseState": "released",
                        "changePath": "nowhere",
                    }
                ],
            }
        ).encode(),
        json.dumps(
            {
                **_fixture(),
                "sites": [{"releaseState": "released", "changePath": "inPlace"}],
            }
        ).encode(),
        json.dumps(_fixture("ffffffff-0000-4000-8000-000000000009")).encode(),
    ],
)
def test_malformed_or_mismatched_release_view_maps_to_503(body: bytes) -> None:
    transport = FaultInjectingTransport(status=200, body=body)
    with pytest.raises(TmfApiError) as excinfo:
        _client(transport).get_release_view(PROJECT_ID)
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "ProjectManagementUnavailable"
    assert len(transport.calls) == 1, "no retries in the request path"


def test_token_provider_failure_maps_to_503_without_leaking_detail() -> None:
    transport = FakeTransport([])

    def failing_provider() -> str:
        raise RuntimeError(f"token exchange failed for secret {SECRET}")

    client = project_client.ProjectClient(
        parameter_name=PARAM_NAME,
        token_provider=failing_provider,
        transport=transport,
        ssm_client=FakeSSM(value=ENDPOINT),
    )
    with pytest.raises(TmfApiError) as excinfo:
        client.get_release_view(PROJECT_ID)
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "ProjectManagementUnavailable"
    assert SECRET not in (excinfo.value.message or "")
    assert transport.calls == []


def test_a_failed_read_is_not_retried_in_the_request_path() -> None:
    """One bounded call per read: the client does not retry; the caller's
    idempotent retry re-reads fresh (nothing stored from the failed read)."""
    transport = FakeTransport([(503, b""), (200, _fixture())])
    client = _client(transport)
    with pytest.raises(TmfApiError) as excinfo:
        client.get_release_view(PROJECT_ID)
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert len(transport.calls) == 1, "no retry inside the request path"
    view = client.get_release_view(PROJECT_ID)
    assert view.customerProjectId == PROJECT_ID
    assert len(transport.calls) == 2, "nothing from the failed read was stored"


def test_client_keeps_no_store() -> None:
    source = inspect.getsource(project_client)
    assert "repository" not in source
    assert "dsql" not in source.lower()


# --------------------------------------------------------------------------
# Secret hygiene — T-9/T-10/I2 — and reuse of the delivered M2M secret
# --------------------------------------------------------------------------


def test_token_and_secret_appear_in_no_log_record_exception_or_payload(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cases: list[tuple[Any, Any]] = [
        (FakeTransport([(200, _fixture())]), FakeSSM(value=ENDPOINT)),
        (FaultInjectingTransport(status=503, body=b""), FakeSSM(value=ENDPOINT)),
        (FaultInjectingTransport(status=404, body=b""), FakeSSM(value=ENDPOINT)),
        (FaultInjectingTransport(raises=TimeoutError()), FakeSSM(value=ENDPOINT)),
        (
            FaultInjectingTransport(status=200, body=b"not-json"),
            FakeSSM(value=ENDPOINT),
        ),
        (FakeTransport([]), FakeSSM(raises=RuntimeError(f"secret {SECRET}"))),
        (FakeTransport([]), FakeSSM(value=f"https://{SECRET}.example.com/bad")),
    ]
    for transport, ssm in cases:
        client = _client(transport, ssm=ssm)
        with caplog.at_level(logging.DEBUG):
            try:
                view = client.get_release_view(PROJECT_ID)
            except TmfApiError as exc:
                assert SECRET not in str(exc)
                assert TOKEN not in str(exc)
                assert SECRET not in (exc.message or "")
                assert TOKEN not in (exc.message or "")
            else:
                rendered = view.model_dump_json()
                assert SECRET not in rendered
                assert TOKEN not in rendered
    for record in caplog.records:
        assert SECRET not in record.getMessage()
        assert TOKEN not in record.getMessage()


def test_default_token_provider_reuses_the_component_m2m_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No new secret: the default token provider delegates to the delivered
    ``product_ordering.m2m`` provider and the client never reads a secret."""
    from product_ordering import m2m

    monkeypatch.setattr(m2m, "m2m_token_provider", lambda: lambda: TOKEN)
    transport = FakeTransport([(200, _fixture())])
    client = project_client.ProjectClient(
        parameter_name=PARAM_NAME,
        transport=transport,
        ssm_client=FakeSSM(value=ENDPOINT),
    )
    view = client.get_release_view(PROJECT_ID)
    assert view.customerProjectId == PROJECT_ID
    assert transport.calls[0]["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert m2m.M2M_SECRET_NAME == "galaxy/dev/product-ordering/m2m-client-secret"
    assert "get_secret_value" not in inspect.getsource(project_client)


# --------------------------------------------------------------------------
# Timeouts (connect 2 s / read 10 s) and the real bounded transport
# --------------------------------------------------------------------------


def test_timeouts_are_connect_2s_read_10s() -> None:
    assert project_client.CONNECT_TIMEOUT_S == 2.0
    assert project_client.READ_TIMEOUT_S == 10.0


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


def _bounded_transport(
    *, max_bytes: int = 1024 * 1024
) -> project_client._BoundedTransport:
    return project_client._BoundedTransport(
        connect_timeout_s=project_client.CONNECT_TIMEOUT_S,
        read_timeout_s=project_client.READ_TIMEOUT_S,
        max_bytes=max_bytes,
    )


def _local_url(server: Any) -> str:
    port = server.server_address[1]
    return (
        f"http://127.0.0.1:{port}/tmf-api/projectManagement/v5/"
        f"customerProject/{PROJECT_ID}/releaseView"
    )


def test_bounded_transport_returns_200_and_the_body(server: Any) -> None:
    server.response_body = json.dumps(_fixture()).encode("utf-8")
    server.response_status = 200
    status, body = _bounded_transport().get(url=_local_url(server), headers={})
    assert status == 200
    assert json.loads(body)["customerProjectId"] == PROJECT_ID


def test_bounded_transport_non_200_returns_status_and_empty_body(server: Any) -> None:
    server.response_body = b'{"code":"404"}'
    server.response_status = 404
    status, body = _bounded_transport().get(url=_local_url(server), headers={})
    assert status == 404
    assert body == b""


def test_bounded_transport_rejects_an_oversized_response(server: Any) -> None:
    server.response_body = b"x" * 4096
    server.response_status = 200
    with pytest.raises(ValueError, match="response too large"):
        _bounded_transport(max_bytes=1024).get(url=_local_url(server), headers={})


def test_bounded_transport_sends_the_request_headers(server: Any) -> None:
    server.response_body = b"{}"
    server.response_status = 200
    status, _body = _bounded_transport().get(
        url=_local_url(server), headers={"Authorization": f"Bearer {TOKEN}"}
    )
    assert status == 200
    received = {k.lower(): v for k, v in getattr(server, "request_headers", {}).items()}
    assert received.get("authorization") == f"Bearer {TOKEN}"


def test_slow_first_byte_is_not_cut_at_the_connect_timeout(server: Any) -> None:
    """The first byte has the read budget: an idle upstream answers slowly."""
    server.response_body = b"{}"
    server.response_delay = 0.6
    transport = project_client._BoundedTransport(
        connect_timeout_s=0.2, read_timeout_s=5.0, max_bytes=1024
    )
    assert transport.get(url=_local_url(server), headers={}) == (200, b"{}")
