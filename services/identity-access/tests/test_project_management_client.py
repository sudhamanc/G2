"""Unit tests for the group-deletion guard's project-management client (task 3.3).

The client reads the project-management API base URL from the SSM parameter
named by ``GALAXY_PM_API_ENDPOINT_PARAMETER`` once per execution environment,
validates the resolved value against the pinned API Gateway host pattern before
any token is sent (ADV-3: no userinfo, port, path, query or fragment; a
malformed value is refused with 503, no request, no token and is not cached),
and performs one bounded GET of the customer-project collection filtered by
``ownerGroupId`` with the caller's forwarded bearer token, ``X-Correlation-Id``
and ``traceparent``.

Covered:

- constants: 1 s connect / 10 s total timeout, 256 KiB response cap, 10 listed
  projects, 120-character names;
- the config reader for ``GALAXY_PM_API_ENDPOINT_PARAMETER``;
- missing/empty/whitespace env var, SSM lookup failure (timeout, error) and a
  malformed SSM value: 503 ``ServiceUnavailable`` ``The policy configuration is
  unavailable``, no request made, no token sent, malformed value never logged
  and never cached (one error log carrying the parameter name and correlation
  id);
- the validated base URL: used, normalised (optional trailing slash) and cached
  per execution environment; the allowed shapes pass and every disallowed shape
  (http, foreign host, port, userinfo, path, query, fragment, wrong region,
  wrong API-id length, uppercase, whitespace, non-URL, non-string) is refused;
- the forwarded read: exact URL/query, ``Authorization``, ``X-Correlation-Id``,
  ``traceparent``, canonical UUID input and refusal of non-UUID input before
  any SSM read or request;
- 200 with ``X-Total-Count`` 0 → empty result; 200 non-empty → bounded list
  (≤ 10 projects, names truncated to 120 chars) with the bounded
  ``GroupOwnsProjects`` message and ``N = total − listed``; closed parsing of
  ``id``, ``name`` and ``X-Total-Count`` only;
- every other status (401/403/404/5xx/3xx), timeout, connection error, oversize
  body and malformed body/header → 503 ``ServiceUnavailable`` ``The
  project-management service is unreachable; the user group was not deleted``
  with no retry;
- the default ``urllib.request`` transport: no redirects followed, bounded read
  and total timeout, HTTP error statuses surfaced to the client;
- the forwarded token appears in the outbound ``Authorization`` header but is
  never logged and never placed in any raised error message.
"""

from __future__ import annotations

import io
import json
import logging
import urllib.error
import urllib.request
import uuid
from typing import Any, Self

import pytest
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from identity_access import config
from identity_access import project_management_client as pmc

PARAMETER_ENV = "GALAXY_PM_API_ENDPOINT_PARAMETER"
PARAMETER_NAME = "/galaxy/dev/project-management/api-endpoint"
API_ID = "a1b2c3d4e5"
VALID_BASE = f"https://{API_ID}.execute-api.us-east-2.amazonaws.com"
GROUP_ID = "b1c2d3e4-0000-4000-8000-000000000003"
TOKEN_VALUE = "secret-forwarded-token-do-not-leak"
TOKEN = f"Bearer {TOKEN_VALUE}"
CORRELATION_ID = "corr-guard-1"
TRACEPARENT = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
POLICY_CONFIG_UNAVAILABLE = "The policy configuration is unavailable"
UNREACHABLE = (
    "The project-management service is unreachable; the user group was not deleted"
)
COLLECTION_PATH = "/tmf-api/projectManagement/v5/customerProject"

#: Every SSM value shape that must fail closed (ADV-3).
INVALID_BASE_URLS: list[Any] = [
    f"http://{API_ID}.execute-api.us-east-2.amazonaws.com",
    "https://evil.example",
    f"https://{API_ID}.execute-api.us-east-2.amazonaws.com:443",
    f"https://{API_ID}.execute-api.us-east-2.amazonaws.com:8443",
    f"https://admin:pass@{API_ID}.execute-api.us-east-2.amazonaws.com",
    f"https://user@{API_ID}.execute-api.us-east-2.amazonaws.com",
    f"https://{API_ID}.execute-api.us-east-2.amazonaws.com/tmf-api/projectManagement/v5",
    f"https://{API_ID}.execute-api.us-east-2.amazonaws.com//",
    f"https://{API_ID}.execute-api.us-east-2.amazonaws.com?ownerGroupId=x",
    f"https://{API_ID}.execute-api.us-east-2.amazonaws.com#fragment",
    f"https://{API_ID}.execute-api.us-east-1.amazonaws.com",
    "https://a1b2c3d4.execute-api.us-east-2.amazonaws.com",
    "https://a1b2c3d4e5f.execute-api.us-east-2.amazonaws.com",
    "https://A1B2C3D4E5.execute-api.us-east-2.amazonaws.com",
    f"https://{API_ID}.execute-api.us-east-2.amazonaws.com\n",
    f" https://{API_ID}.execute-api.us-east-2.amazonaws.com",
    "not a url",
    "",
    "   ",
    None,
    123,
]


@pytest.fixture(autouse=True)
def _reset_guard_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PARAMETER_ENV, PARAMETER_NAME)
    monkeypatch.setattr(pmc, "_VALIDATED_BASE_URL", None, raising=False)
    monkeypatch.setattr(pmc, "_default_client", None, raising=False)


class FakeTransport:
    """Records every outbound request; returns a scripted response or raises."""

    def __init__(
        self,
        response: Any = None,
        raises: BaseException | None = None,
    ) -> None:
        self.response = response
        self.raises = raises
        self.calls: list[dict[str, Any]] = []

    def get(self, *, url: str, headers: dict[str, str]) -> Any:
        self.calls.append({"url": url, "headers": dict(headers)})
        if self.raises is not None:
            raise self.raises
        return self.response


class RecordingResolver:
    """Records SSM parameter-name lookups; returns a scripted value or raises."""

    def __init__(
        self,
        value: Any = VALID_BASE,
        raises: BaseException | None = None,
    ) -> None:
        self.value = value
        self.raises = raises
        self.calls: list[str] = []

    def __call__(self, parameter_name: str) -> Any:
        self.calls.append(parameter_name)
        if self.raises is not None:
            raise self.raises
        return self.value


class FakeSSM:
    """Minimal boto3 SSM client stand-in (records ``get_parameter`` calls)."""

    def __init__(
        self,
        response: Any = None,
        raises: BaseException | None = None,
    ) -> None:
        self.response = response
        self.raises = raises
        self.calls: list[dict[str, Any]] = []

    def get_parameter(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.raises is not None:
            raise self.raises
        return self.response


class FakeUrllibResponse:
    """Minimal ``urlopen`` response stand-in (tracks bytes read)."""

    def __init__(
        self,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
        body: bytes = b"[]",
    ) -> None:
        self.status = status
        self.headers = headers or {}
        self._body = body
        self._pos = 0
        self.bytes_read = 0

    def read(self, amount: int = -1) -> bytes:
        if amount < 0:
            amount = len(self._body) - self._pos
        chunk = self._body[self._pos : self._pos + amount]
        self._pos += len(chunk)
        self.bytes_read += len(chunk)
        return chunk

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> bool:
        return False


class FakeOpener:
    """Minimal ``urllib`` opener stand-in (records request and timeout)."""

    def __init__(self, result: Any) -> None:
        self.result = result
        self.calls: list[dict[str, Any]] = []

    def open(
        self, request: urllib.request.Request, timeout: float | None = None
    ) -> Any:
        self.calls.append(
            {
                "method": request.get_method(),
                "url": request.full_url,
                "headers": {
                    key.lower(): value for key, value in request.header_items()
                },
                "timeout": timeout,
            }
        )
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


def _client(resolver: Any, transport: Any) -> Any:
    return pmc.ProjectManagementClient(parameter_resolver=resolver, transport=transport)


def _read(
    client: Any,
    *,
    group_id: Any = GROUP_ID,
    authorization: str = TOKEN,
    correlation_id: str | None = CORRELATION_ID,
    traceparent: str | None = TRACEPARENT,
) -> Any:
    return client.list_group_owned_projects(
        group_id,
        authorization=authorization,
        correlation_id=correlation_id,
        traceparent=traceparent,
    )


def _assert_503(exc_info: pytest.ExceptionInfo[TmfApiError], message: str) -> None:
    err = exc_info.value
    assert err.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert err.code == "503"
    assert err.reason == "ServiceUnavailable"
    assert err.message == message


def _item(index: int = 1, *, name: str | None = None) -> dict[str, Any]:
    return {
        "id": f"proj-{index}",
        "name": name if name is not None else f"Project {index}",
        "href": f"/tmf-api/projectManagement/v5/customerProject/proj-{index}",
        "@type": "CustomerProject",
    }


def _http(
    status: int = 200,
    headers: dict[str, str] | None = None,
    body: bytes = b"[]",
) -> Any:
    return pmc.HttpResponse(status=status, headers=headers or {}, body=body)


def _empty_response() -> Any:
    return _http(200, {"X-Total-Count": "0"}, b"[]")


def _collection(items: list[dict[str, Any]], total: int | None = None) -> Any:
    count = len(items) if total is None else total
    return _http(
        200,
        {"X-Total-Count": str(count)},
        json.dumps(items).encode("utf-8"),
    )


# ==========================================================================
# Constants and configuration reader
# ==========================================================================


def test_client_constants_match_design() -> None:
    assert pmc.CONNECT_TIMEOUT_S == 1.0
    assert pmc.TOTAL_TIMEOUT_S == 10.0
    assert pmc.MAX_RESPONSE_BYTES == 256 * 1024
    assert pmc.MAX_LISTED_PROJECTS == 10
    assert pmc.MAX_PROJECT_NAME_CHARS == 120
    assert pmc.PROJECT_MANAGEMENT_BASE_PATH == "/tmf-api/projectManagement/v5"
    assert pmc.CUSTOMER_PROJECT_PATH == COLLECTION_PATH
    assert config.PM_API_ENDPOINT_PARAMETER_ENV == PARAMETER_ENV


def test_config_reads_the_ssm_parameter_name_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(PARAMETER_ENV, f"  {PARAMETER_NAME}  ")
    assert config.pm_api_endpoint_parameter() == PARAMETER_NAME
    monkeypatch.setenv(PARAMETER_ENV, "")
    assert config.pm_api_endpoint_parameter() == ""
    monkeypatch.delenv(PARAMETER_ENV, raising=False)
    assert config.pm_api_endpoint_parameter() == ""


# ==========================================================================
# Base URL resolution: env var, SSM and validation (ADV-3)
# ==========================================================================


def test_missing_environment_variable_is_503_policy_configuration_unavailable(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv(PARAMETER_ENV, raising=False)
    transport = FakeTransport(response=_empty_response())
    resolver = RecordingResolver(VALID_BASE)
    client = _client(resolver, transport)

    with caplog.at_level(logging.ERROR), pytest.raises(TmfApiError) as exc_info:
        _read(client)

    _assert_503(exc_info, POLICY_CONFIG_UNAVAILABLE)
    assert resolver.calls == []
    assert transport.calls == []
    assert TOKEN_VALUE not in caplog.text
    assert len([r for r in caplog.records if r.levelno >= logging.ERROR]) == 1


def test_empty_environment_variable_is_503_before_any_ssm_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(PARAMETER_ENV, "")
    transport = FakeTransport(response=_empty_response())
    resolver = RecordingResolver(VALID_BASE)
    client = _client(resolver, transport)

    with pytest.raises(TmfApiError) as exc_info:
        _read(client)

    _assert_503(exc_info, POLICY_CONFIG_UNAVAILABLE)
    assert resolver.calls == []
    assert transport.calls == []


def test_whitespace_environment_variable_is_503_before_any_ssm_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(PARAMETER_ENV, "   ")
    transport = FakeTransport(response=_empty_response())
    resolver = RecordingResolver(VALID_BASE)
    client = _client(resolver, transport)

    with pytest.raises(TmfApiError) as exc_info:
        _read(client)

    _assert_503(exc_info, POLICY_CONFIG_UNAVAILABLE)
    assert resolver.calls == []
    assert transport.calls == []


@pytest.mark.parametrize(
    "failure",
    [RuntimeError("ssm down"), TimeoutError(), OSError("ssm unreachable")],
)
def test_ssm_lookup_failure_is_503_policy_configuration_unavailable_and_not_cached(
    failure: BaseException, caplog: pytest.LogCaptureFixture
) -> None:
    transport = FakeTransport(response=_empty_response())
    resolver = RecordingResolver(VALID_BASE, raises=failure)
    client = _client(resolver, transport)

    with caplog.at_level(logging.ERROR):
        for _ in range(2):
            with pytest.raises(TmfApiError) as exc_info:
                _read(client)
            _assert_503(exc_info, POLICY_CONFIG_UNAVAILABLE)

    err = exc_info.value
    assert resolver.calls == [PARAMETER_NAME, PARAMETER_NAME]
    assert transport.calls == []
    assert err.__cause__ is None
    assert err.__suppress_context__ is True
    assert "ssm down" not in (err.message or "")
    assert TOKEN_VALUE not in caplog.text
    assert "ssm down" not in caplog.text
    error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(error_records) == 2
    assert all(PARAMETER_NAME in r.getMessage() for r in error_records)
    assert all(
        getattr(r, "correlation_id", None) == CORRELATION_ID for r in error_records
    )


@pytest.mark.parametrize("value", INVALID_BASE_URLS)
def test_invalid_ssm_base_url_is_503_with_no_request_no_token_and_not_cached(
    value: Any, caplog: pytest.LogCaptureFixture
) -> None:
    transport = FakeTransport(response=_empty_response())
    resolver = RecordingResolver(value)
    client = _client(resolver, transport)

    with caplog.at_level(logging.ERROR):
        for _ in range(2):
            with pytest.raises(TmfApiError) as exc_info:
                _read(client)
            _assert_503(exc_info, POLICY_CONFIG_UNAVAILABLE)
            assert TOKEN_VALUE not in (exc_info.value.message or "")

    assert resolver.calls == [PARAMETER_NAME, PARAMETER_NAME]
    assert transport.calls == []
    assert TOKEN_VALUE not in caplog.text
    if isinstance(value, str) and len(value.strip()) > 3:
        assert value.strip() not in caplog.text
    error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(error_records) == 2
    assert all(PARAMETER_NAME in r.getMessage() for r in error_records)
    assert all(
        getattr(r, "correlation_id", None) == CORRELATION_ID for r in error_records
    )


@pytest.mark.parametrize("value", [VALID_BASE, f"{VALID_BASE}/"])
def test_validated_base_url_is_used_normalised_and_cached_across_clients(
    value: str,
) -> None:
    transport = FakeTransport(response=_empty_response())
    resolver = RecordingResolver(value)
    first = _client(resolver, transport)
    second = _client(resolver, transport)

    assert _read(first).is_empty is True
    assert _read(second).is_empty is True

    assert resolver.calls == [PARAMETER_NAME]
    assert len(transport.calls) == 2
    expected_url = (
        f"{VALID_BASE}{COLLECTION_PATH}?ownerGroupId={GROUP_ID}&fields=id,name&limit=10"
    )
    assert transport.calls[0]["url"] == expected_url
    assert transport.calls[1]["url"] == expected_url
    assert transport.calls[0]["headers"] == {
        "Authorization": TOKEN,
        "Accept": "application/json",
        "X-Correlation-Id": CORRELATION_ID,
        "traceparent": TRACEPARENT,
    }


def test_reset_endpoint_cache_forces_a_fresh_parameter_read() -> None:
    transport = FakeTransport(response=_empty_response())
    resolver = RecordingResolver(VALID_BASE)
    client = _client(resolver, transport)

    _read(client)
    pmc.reset_endpoint_cache()
    _read(client)

    assert resolver.calls == [PARAMETER_NAME, PARAMETER_NAME]
    assert len(transport.calls) == 2


# ==========================================================================
# The forwarded read: UUID input, URL and headers
# ==========================================================================


def test_group_id_is_canonicalised_and_only_a_uuid_reaches_the_url() -> None:
    transport = FakeTransport(response=_empty_response())
    resolver = RecordingResolver(VALID_BASE)
    client = _client(resolver, transport)

    _read(client, group_id=uuid.UUID(GROUP_ID.upper()))
    _read(client, group_id=GROUP_ID.upper())

    expected_url = (
        f"{VALID_BASE}{COLLECTION_PATH}?ownerGroupId={GROUP_ID}&fields=id,name&limit=10"
    )
    assert transport.calls[0]["url"] == expected_url
    assert transport.calls[1]["url"] == expected_url


@pytest.mark.parametrize(
    "bad_group_id",
    [
        "not-a-uuid",
        "",
        "b1c2d3e4-0000-4000-8000-00000000000g",
        "../../etc/passwd",
        f"{GROUP_ID}/extra",
        f"{GROUP_ID}?ownerGroupId=other",
    ],
)
def test_non_uuid_group_id_is_refused_before_any_ssm_read_or_request(
    bad_group_id: Any,
) -> None:
    transport = FakeTransport(response=_empty_response())
    resolver = RecordingResolver(VALID_BASE)
    client = _client(resolver, transport)

    with pytest.raises(TmfApiError) as exc_info:
        _read(client, group_id=bad_group_id)

    err = exc_info.value
    assert err.kind is TmfErrorKind.VALIDATION
    assert err.reason == "InvalidInput"
    assert err.message == "groupId must be a UUID"
    assert resolver.calls == []
    assert transport.calls == []


@pytest.mark.parametrize(
    "override",
    [
        {"traceparent": "00-abc\r\nX-Injected: 1"},
        {"traceparent": "00-abc\nX-Injected: 1"},
        {"correlation_id": "corr\x00id"},
        {"authorization": "Bearer tok\r\nX-Injected: 1"},
        {"authorization": ""},
        {"authorization": "   "},
    ],
)
def test_unsafe_or_missing_request_header_is_refused_before_any_request(
    override: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    transport = FakeTransport(response=_empty_response())
    resolver = RecordingResolver(VALID_BASE)
    client = _client(resolver, transport)

    with caplog.at_level(logging.WARNING), pytest.raises(TmfApiError) as exc_info:
        _read(client, **override)

    _assert_503(exc_info, UNREACHABLE)
    assert transport.calls == []
    assert TOKEN_VALUE not in caplog.text
    assert "X-Injected" not in caplog.text


def test_optional_correlation_and_traceparent_headers_are_omitted_when_absent() -> None:
    transport = FakeTransport(response=_empty_response())
    client = _client(RecordingResolver(VALID_BASE), transport)

    _read(client, correlation_id=None, traceparent=None)

    headers = transport.calls[0]["headers"]
    assert headers["Authorization"] == TOKEN
    assert "X-Correlation-Id" not in headers
    assert "traceparent" not in headers


# ==========================================================================
# Result mapping: 200 empty and non-empty, bounded list and message
# ==========================================================================


def test_200_with_x_total_count_zero_is_an_empty_result() -> None:
    transport = FakeTransport(response=_empty_response())
    client = _client(RecordingResolver(VALID_BASE), transport)

    result = _read(client)

    assert result.is_empty is True
    assert result.total == 0
    assert result.projects == ()


def test_200_with_one_project_reads_only_id_and_name() -> None:
    item = _item(1, name="Acme Phase 3 — OTT security")
    item["ownerUserId"] = "leaked-user"
    item["description"] = "ignored-description"
    response = _http(200, {"X-Total-Count": "1"}, json.dumps([item]).encode("utf-8"))
    client = _client(RecordingResolver(VALID_BASE), FakeTransport(response))

    result = _read(client)

    assert result.is_empty is False
    assert result.total == 1
    assert len(result.projects) == 1
    assert result.projects[0].id == "proj-1"
    assert result.projects[0].name == "Acme Phase 3 — OTT security"
    message = result.blocked_message("Connectivity PMs")
    assert message == (
        "User group 'Connectivity PMs' owns projects: "
        "proj-1 (Acme Phase 3 — OTT security)"
    )
    assert "leaked-user" not in message
    assert "ignored-description" not in message


def test_200_with_ten_projects_lists_all_without_the_more_suffix() -> None:
    items = [_item(i) for i in range(1, 11)]
    client = _client(
        RecordingResolver(VALID_BASE),
        FakeTransport(_collection(items, total=10)),
    )

    result = _read(client)

    assert len(result.projects) == 10
    assert result.total == 10
    assert [ref.id for ref in result.projects] == [f"proj-{i}" for i in range(1, 11)]
    message = result.blocked_message("Connectivity PMs")
    assert "more" not in message
    assert message.endswith("proj-10 (Project 10)")


@pytest.mark.parametrize(
    ("count", "reported_total", "expected_tail"),
    [
        (1, 1, ""),
        (2, 2, ""),
        (1, 15, ", and 14 more"),
        (10, 10, ""),
        (11, 11, ", and 1 more"),
        (11, 25, ", and 15 more"),
    ],
)
def test_bounded_message_format_and_extra_count(
    count: int, reported_total: int, expected_tail: str
) -> None:
    items = [_item(i) for i in range(1, count + 1)]
    client = _client(
        RecordingResolver(VALID_BASE),
        FakeTransport(_collection(items, total=reported_total)),
    )

    result = _read(client)

    assert len(result.projects) == min(count, 10)
    assert result.total == reported_total
    assert [ref.id for ref in result.projects] == [
        f"proj-{i}" for i in range(1, min(count, 10) + 1)
    ]
    listed = ", ".join(f"{item['id']} ({item['name']})" for item in items[:10])
    assert result.blocked_message("Connectivity PMs") == (
        f"User group 'Connectivity PMs' owns projects: {listed}{expected_tail}"
    )


def test_project_names_are_truncated_to_120_characters() -> None:
    long_name = "N" * 150
    client = _client(
        RecordingResolver(VALID_BASE),
        FakeTransport(_collection([_item(1, name=long_name)], total=1)),
    )

    result = _read(client)

    assert len(result.projects[0].name) == 120
    assert result.projects[0].name == "N" * 120
    message = result.blocked_message("Connectivity PMs")
    assert "N" * 120 in message
    assert "N" * 121 not in message


def test_parsing_reads_only_id_name_and_x_total_count() -> None:
    item = _item(1, name="Alpha")
    item["ownerDisplayName"] = "leaked-label"
    response = _http(
        200,
        {"x-total-count": "1", "X-Result-Count": "999"},
        json.dumps([item]).encode("utf-8"),
    )
    client = _client(RecordingResolver(VALID_BASE), FakeTransport(response))

    result = _read(client)

    assert result.projects[0].id == "proj-1"
    assert result.projects[0].name == "Alpha"
    assert result.blocked_message("Connectivity PMs") == (
        "User group 'Connectivity PMs' owns projects: proj-1 (Alpha)"
    )


# ==========================================================================
# Failure mapping: status, timeout, connection, oversize, malformed body
# ==========================================================================


@pytest.mark.parametrize(
    "status",
    [201, 204, 301, 302, 307, 400, 401, 403, 404, 409, 429, 500, 502, 503, 504],
)
def test_non_200_status_is_503_unreachable_without_retry_or_redirect_following(
    status: int, caplog: pytest.LogCaptureFixture
) -> None:
    response = _http(
        status,
        {"X-Total-Count": "0", "Location": "https://evil.example/steal"},
        b"[]",
    )
    transport = FakeTransport(response=response)
    client = _client(RecordingResolver(VALID_BASE), transport)

    with caplog.at_level(logging.WARNING), pytest.raises(TmfApiError) as exc_info:
        _read(client)

    _assert_503(exc_info, UNREACHABLE)
    assert len(transport.calls) == 1
    assert "evil.example" not in transport.calls[0]["url"]
    assert TOKEN_VALUE not in caplog.text
    assert TOKEN_VALUE not in (exc_info.value.message or "")


def test_transport_timeout_is_503_unreachable() -> None:
    transport = FakeTransport(raises=TimeoutError())
    client = _client(RecordingResolver(VALID_BASE), transport)

    with pytest.raises(TmfApiError) as exc_info:
        _read(client)

    _assert_503(exc_info, UNREACHABLE)
    assert len(transport.calls) == 1
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ is True


def test_connection_error_is_503_unreachable_without_exception_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    failure = ConnectionError(f"connection refused; secret {TOKEN}")
    transport = FakeTransport(raises=failure)
    client = _client(RecordingResolver(VALID_BASE), transport)

    with caplog.at_level(logging.WARNING), pytest.raises(TmfApiError) as exc_info:
        _read(client)

    _assert_503(exc_info, UNREACHABLE)
    err = exc_info.value
    assert len(transport.calls) == 1
    assert "connection refused" not in (err.message or "")
    assert err.__cause__ is None
    assert err.__suppress_context__ is True
    assert TOKEN_VALUE not in caplog.text


def test_oversize_response_body_is_503_unreachable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    body = b"x" * (pmc.MAX_RESPONSE_BYTES + 1)
    transport = FakeTransport(response=_http(200, {"X-Total-Count": "0"}, body))
    client = _client(RecordingResolver(VALID_BASE), transport)

    with caplog.at_level(logging.WARNING), pytest.raises(TmfApiError) as exc_info:
        _read(client)

    _assert_503(exc_info, UNREACHABLE)
    assert len(transport.calls) == 1
    assert TOKEN_VALUE not in caplog.text


@pytest.mark.parametrize(
    ("body", "headers"),
    [
        (b"not json", {"X-Total-Count": "1"}),
        (b"{}", {"X-Total-Count": "1"}),
        (b"[1]", {"X-Total-Count": "1"}),
        (b'[{"id": "proj-1"}]', {"X-Total-Count": "1"}),
        (b'[{"name": "Alpha"}]', {"X-Total-Count": "1"}),
        (b'[{"id": 1, "name": "Alpha"}]', {"X-Total-Count": "1"}),
        (b'[{"id": "proj-1", "name": 7}]', {"X-Total-Count": "1"}),
        (b'[{"id": "", "name": "Alpha"}]', {"X-Total-Count": "1"}),
        (b"[]", {}),
        (b"[]", {"X-Total-Count": "-1"}),
        (b"[]", {"X-Total-Count": "abc"}),
        (b"[]", {"X-Total-Count": ""}),
        (b'[{"id": "proj-1", "name": "Alpha"}]', {"X-Total-Count": "0"}),
        (b"[]", {"X-Total-Count": "3"}),
        (
            b'[{"id": "proj-1", "name": "Alpha"}, {"id": "proj-2", "name": "Beta"}]',
            {"X-Total-Count": "1"},
        ),
        (b"\xff\xfe", {"X-Total-Count": "0"}),
    ],
)
def test_malformed_200_body_or_count_header_is_503_unreachable(
    body: bytes,
    headers: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    transport = FakeTransport(response=_http(200, headers, body))
    client = _client(RecordingResolver(VALID_BASE), transport)

    with caplog.at_level(logging.WARNING), pytest.raises(TmfApiError) as exc_info:
        _read(client)

    _assert_503(exc_info, UNREACHABLE)
    assert len(transport.calls) == 1
    assert TOKEN_VALUE not in caplog.text
    assert TOKEN_VALUE not in (exc_info.value.message or "")


# ==========================================================================
# Token hygiene
# ==========================================================================


def test_token_is_sent_but_never_logged_or_placed_in_an_error_message(
    caplog: pytest.LogCaptureFixture,
) -> None:
    failure = RuntimeError(f"boom {TOKEN} {TOKEN_VALUE}")
    transport = FakeTransport(raises=failure)
    client = _client(RecordingResolver(VALID_BASE), transport)

    with caplog.at_level(logging.WARNING), pytest.raises(TmfApiError) as exc_info:
        _read(client)

    _assert_503(exc_info, UNREACHABLE)
    assert transport.calls[0]["headers"]["Authorization"] == TOKEN
    assert TOKEN not in caplog.text
    assert TOKEN_VALUE not in caplog.text
    assert TOKEN not in (exc_info.value.message or "")
    assert TOKEN_VALUE not in (exc_info.value.message or "")


def test_successful_read_logs_no_token(caplog: pytest.LogCaptureFixture) -> None:
    transport = FakeTransport(response=_empty_response())
    client = _client(RecordingResolver(VALID_BASE), transport)

    with caplog.at_level(logging.WARNING):
        result = _read(client)

    assert result.is_empty is True
    assert transport.calls[0]["headers"]["Authorization"] == TOKEN
    assert TOKEN_VALUE not in caplog.text


# ==========================================================================
# Default SSM resolver (boto3 get_parameter, WithDecryption=False)
# ==========================================================================


def test_default_resolver_calls_ssm_get_parameter_without_decryption(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import boto3

    created: list[tuple[str, dict[str, Any]]] = []
    ssm = FakeSSM({"Parameter": {"Value": VALID_BASE}})

    def fake_client(service: str, **kwargs: Any) -> Any:
        created.append((service, kwargs))
        return ssm

    monkeypatch.setattr(boto3, "client", fake_client)
    transport = FakeTransport(response=_empty_response())
    client = pmc.ProjectManagementClient(transport=transport)

    result = _read(client)

    assert result.is_empty is True
    assert created == [("ssm", {"region_name": "us-east-2"})]
    assert ssm.calls == [{"Name": PARAMETER_NAME, "WithDecryption": False}]
    assert len(transport.calls) == 1


def test_default_resolver_ssm_error_is_503_without_exception_text(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import boto3

    ssm = FakeSSM(raises=RuntimeError("ParameterNotFound: /galaxy/dev/..."))
    monkeypatch.setattr(boto3, "client", lambda *a, **k: ssm)
    transport = FakeTransport(response=_empty_response())
    client = pmc.ProjectManagementClient(transport=transport)

    with caplog.at_level(logging.ERROR), pytest.raises(TmfApiError) as exc_info:
        _read(client)

    _assert_503(exc_info, POLICY_CONFIG_UNAVAILABLE)
    err = exc_info.value
    assert "ParameterNotFound" not in (err.message or "")
    assert err.__cause__ is None
    assert err.__suppress_context__ is True
    assert transport.calls == []
    assert "ParameterNotFound" not in caplog.text


@pytest.mark.parametrize(
    "response",
    [{"Parameter": {}}, {}, {"Parameter": "nope"}, {"Parameter": {"Value": 7}}],
)
def test_default_resolver_malformed_ssm_response_is_503(
    monkeypatch: pytest.MonkeyPatch, response: Any
) -> None:
    import boto3

    ssm = FakeSSM(response)
    monkeypatch.setattr(boto3, "client", lambda *a, **k: ssm)
    transport = FakeTransport(response=_empty_response())
    client = pmc.ProjectManagementClient(transport=transport)

    with pytest.raises(TmfApiError) as exc_info:
        _read(client)

    _assert_503(exc_info, POLICY_CONFIG_UNAVAILABLE)
    assert transport.calls == []


# ==========================================================================
# Default urllib.request transport: no redirects, bounded read and timeout
# ==========================================================================


def test_default_urllib_transport_reads_with_headers_total_timeout_and_no_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = FakeUrllibResponse(
        status=200,
        headers={"X-Total-Count": "0", "Content-Type": "application/json"},
        body=b"[]",
    )
    opener = FakeOpener(response)
    built: list[Any] = []

    def fake_build_opener(*handlers: Any) -> Any:
        built.extend(handlers)
        return opener

    monkeypatch.setattr(pmc.urllib.request, "build_opener", fake_build_opener)
    url = (
        f"{VALID_BASE}{COLLECTION_PATH}?ownerGroupId={GROUP_ID}&fields=id,name&limit=10"
    )
    transport = pmc.UrllibTransport()

    result = transport.get(
        url=url,
        headers={
            "Authorization": TOKEN,
            "X-Correlation-Id": CORRELATION_ID,
            "traceparent": TRACEPARENT,
        },
    )

    assert result.status == 200
    assert result.headers == {
        "x-total-count": "0",
        "content-type": "application/json",
    }
    assert result.body == b"[]"
    assert len(opener.calls) == 1
    call = opener.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == url
    assert call["headers"]["authorization"] == TOKEN
    assert call["headers"]["x-correlation-id"] == CORRELATION_ID
    assert call["headers"]["traceparent"] == TRACEPARENT
    assert call["timeout"] == pmc.TOTAL_TIMEOUT_S
    redirect_handlers = [
        handler
        for handler in built
        if isinstance(handler, urllib.request.HTTPRedirectHandler)
    ]
    assert len(redirect_handlers) == 1
    assert (
        redirect_handlers[0].redirect_request(
            urllib.request.Request(url),
            None,
            302,
            "Found",
            {},
            "https://evil.example/steal",
        )
        is None
    )


def test_default_transport_returns_http_error_status_without_following(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = urllib.error.HTTPError(
        f"{VALID_BASE}{COLLECTION_PATH}",
        302,
        "Found",
        {"Location": "https://evil.example/steal"},
        io.BytesIO(b"redirect"),
    )
    opener = FakeOpener(error)
    monkeypatch.setattr(pmc.urllib.request, "build_opener", lambda *handlers: opener)
    transport = pmc.UrllibTransport()

    result = transport.get(
        url=f"{VALID_BASE}{COLLECTION_PATH}",
        headers={"Authorization": TOKEN},
    )

    assert result.status == 302
    assert result.body == b""
    assert result.headers.get("location") == "https://evil.example/steal"
    assert len(opener.calls) == 1


def test_default_transport_bounds_the_response_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    oversized = b"x" * (pmc.MAX_RESPONSE_BYTES + 1)
    response = FakeUrllibResponse(
        status=200, headers={"X-Total-Count": "0"}, body=oversized
    )
    opener = FakeOpener(response)
    monkeypatch.setattr(pmc.urllib.request, "build_opener", lambda *handlers: opener)
    client = pmc.ProjectManagementClient(
        parameter_resolver=RecordingResolver(VALID_BASE)
    )

    with pytest.raises(TmfApiError) as exc_info:
        _read(client)

    _assert_503(exc_info, UNREACHABLE)
    assert response.bytes_read == pmc.MAX_RESPONSE_BYTES + 1
    assert len(opener.calls) == 1


# ==========================================================================
# Module-level seam for the handler (task 3.4)
# ==========================================================================


def test_module_level_guard_client_uses_the_replaceable_default_client() -> None:
    transport = FakeTransport(response=_empty_response())
    client = _client(RecordingResolver(VALID_BASE), transport)
    pmc.set_client(client)

    assert pmc.get_client() is client
    result = pmc.list_group_owned_projects(
        GROUP_ID,
        authorization=TOKEN,
        correlation_id=CORRELATION_ID,
        traceparent=TRACEPARENT,
    )
    assert result.is_empty is True
    assert len(transport.calls) == 1
    assert transport.calls[0]["headers"]["Authorization"] == TOKEN

    pmc.set_client(None)
    assert isinstance(pmc.get_client(), pmc.ProjectManagementClient)
