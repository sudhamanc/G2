"""Unit tests for the gateway-guard Lambda package (task 3.4).

Pins the interceptor contract (design › Interceptor contract), the guard
configuration, the fixed tool-error vocabulary (design › Error model) and the
handler's logging/sensitivity rules (threat-model H-1, H-4, I-1, I-12, I-7,
E-8, VI-1, advisory A-1).
"""

from __future__ import annotations

import base64
import json
import logging
import time
from collections.abc import Callable, Iterator, Mapping
from types import SimpleNamespace
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.exceptions import PyJWKClientError

from galaxy_sample_agent.auth import (
    AuthConfig,
    extract_bearer_token,
    get_resolver,
    reset_jwks_resolvers,
)
from galaxy_sample_agent.gateway_guard import config as guard_config
from galaxy_sample_agent.gateway_guard import handler
from galaxy_sample_agent.gateway_guard.config import (
    AUTHORIZATION_HEADER,
    CALLER_TOKEN_HEADER,
    CORRELATION_ID_HEADER,
    DEFAULT_TOOL_COMPONENT_MAP,
    GUARD_TOOL_COMPONENT_MAP_ENV,
    IDEMPOTENCY_SOURCE_HEADER,
    IDEMPOTENCY_TARGET_HEADER,
    SIDE_EFFECTING_TOOLS,
    UNKNOWN_COMPONENT,
    GuardConfig,
)
from galaxy_sample_agent.gateway_guard.error_map import (
    MAX_REASON_CHARS,
    TOOL_ERROR_CODE,
    ToolError,
    category_for_status,
    category_for_transport_error,
    normalize_tool_error,
    sanitize_text,
)
from galaxy_sample_agent.gateway_guard.handler import lambda_handler
from galaxy_sample_agent.gateway_guard.interceptor import (
    REFUSAL_MESSAGE,
    extract_caller_token,
    handle_request_interception,
    handle_response_interception,
    intercept,
)

ISSUER = "https://cognito-idp.us-east-2.amazonaws.com/us-east-2_test"
JWKS_URL = f"{ISSUER}/.well-known/jwks.json"
WEB_CLIENT = "client-web"
M2M_CLIENT = "client-m2m"
KID = "test-key-1"

CORRELATION_ID = "corr-123"
IDEMPOTENCY_KEY = "idem-0123456789abcdef0123456789abcdef"

#: Fixed JSON-RPC error codes the guard itself emits (pinned by tests).
REFUSAL_CODE = -32001
INVALID_REQUEST_CODE = -32600
UNKNOWN_TOOL_CODE = -32601

#: Guard-originated categories (flow control, not component errors).
NO_ACTING_USER = "no_acting_user"
INVALID_REQUEST = "invalid_request"
UNKNOWN_TOOL = "unknown_tool"

TOOL_MAP = dict(DEFAULT_TOOL_COMPONENT_MAP)

# --------------------------------------------------------------------------
# Fake JWKS material (real RSA keys, no network) — mirrors test_auth.py
# --------------------------------------------------------------------------


def _b64url_int(value: int) -> str:
    byte_length = max(1, (value.bit_length() + 7) // 8)
    return (
        base64.urlsafe_b64encode(value.to_bytes(byte_length, "big"))
        .rstrip(b"=")
        .decode()
    )


def _generate_key_pair() -> tuple[str, str, dict[str, str]]:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    public_pem = (
        private.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )
    numbers = private.public_key().public_numbers()
    jwk = {
        "kty": "RSA",
        "use": "sig",
        "alg": "RS256",
        "kid": KID,
        "n": _b64url_int(numbers.n),
        "e": _b64url_int(numbers.e),
    }
    return private_pem, public_pem, jwk


@pytest.fixture(scope="module")
def key_material() -> tuple[str, str, dict[str, str], str]:
    private_pem, public_pem, jwk = _generate_key_pair()
    other_private_pem, _other_public, _other_jwk = _generate_key_pair()
    return private_pem, public_pem, jwk, other_private_pem


class _FakeJwksClient:
    def __init__(self, keys: dict[str, str]) -> None:
        self._keys = keys

    def get_signing_key_from_jwt(self, token: str) -> Any:
        header = jwt.get_unverified_header(token)
        kid = header.get("kid")
        if kid not in self._keys:
            raise PyJWKClientError(f"Unable to find a signing key that matches '{kid}'")
        return SimpleNamespace(key=self._keys[kid])


@pytest.fixture(autouse=True)
def _isolate_jwks_resolvers() -> Any:
    reset_jwks_resolvers()
    yield
    reset_jwks_resolvers()


@pytest.fixture
def guard(
    key_material: tuple[str, str, dict[str, str], str],
) -> Any:
    private_pem, public_pem, jwk, other_private_pem = key_material

    def factory(_url: str) -> _FakeJwksClient:
        return _FakeJwksClient({jwk["kid"]: public_pem})

    reset_jwks_resolvers()
    get_resolver(JWKS_URL, client_factory=factory)
    config = GuardConfig(
        auth=AuthConfig(issuer=ISSUER, audience=(WEB_CLIENT,), jwks_url=JWKS_URL),
        tool_component_map=dict(TOOL_MAP),
    )
    yield SimpleNamespace(
        config=config,
        private_pem=private_pem,
        other_private_pem=other_private_pem,
    )
    reset_jwks_resolvers()


def _sign(claims: dict[str, Any], private_pem: str, *, kid: str = KID) -> str:
    return jwt.encode(claims, private_pem, algorithm="RS256", headers={"kid": kid})


def _user_claims(**overrides: Any) -> dict[str, Any]:
    now = int(time.time())
    claims: dict[str, Any] = {
        "sub": "user-sub-1",
        "token_use": "access",
        "iss": ISSUER,
        "exp": now + 3600,
        "iat": now,
        "client_id": WEB_CLIENT,
        "aud": WEB_CLIENT,
        "cognito:groups": ["catalogManager"],
        "email": "u-2@example.com",
    }
    claims.update(overrides)
    return claims


def _m2m_claims(**overrides: Any) -> dict[str, Any]:
    now = int(time.time())
    claims: dict[str, Any] = {
        "sub": M2M_CLIENT,
        "client_id": M2M_CLIENT,
        "token_use": "access",
        "iss": ISSUER,
        "exp": now + 3600,
        "iat": now,
    }
    claims.update(overrides)
    return claims


def _user_token(guard: Any, **overrides: Any) -> str:
    return _sign(_user_claims(**overrides), guard.private_pem)


# --------------------------------------------------------------------------
# Configuration (design › Configuration › Guard environment)
# --------------------------------------------------------------------------


def test_config__defaults_pin_the_four_tools_and_the_one_side_effecting_tool() -> None:
    assert DEFAULT_TOOL_COMPONENT_MAP == {
        "listProductSpecification": "product-catalog",
        "getProductSpecification": "product-catalog",
        "updateProductSpecification": "product-catalog",
        "list_my_notifications": "notifications",
    }
    assert SIDE_EFFECTING_TOOLS == frozenset({"updateProductSpecification"})
    assert (
        CALLER_TOKEN_HEADER,
        CORRELATION_ID_HEADER,
        IDEMPOTENCY_SOURCE_HEADER,
        IDEMPOTENCY_TARGET_HEADER,
        AUTHORIZATION_HEADER,
    ) == (
        "X-Galaxy-Caller-Token",
        "X-Correlation-Id",
        "X-Galaxy-Idempotency-Key",
        "Idempotency-Key",
        "Authorization",
    )
    assert (
        guard_config.GUARD_TOOL_COMPONENT_MAP_ENV == "GALAXY_GUARD_TOOL_COMPONENT_MAP"
    )


def test_config__from_env_reads_auth_and_the_tool_component_map() -> None:
    mapping = {
        "listProductSpecification": "product-catalog",
        "list_my_notifications": "notifications",
    }
    config = GuardConfig.from_env(
        {
            "GALAXY_AUTH_ISSUER": ISSUER,
            "GALAXY_AUTH_JWKS_URL": JWKS_URL,
            "GALAXY_AUTH_AUDIENCE": f" {WEB_CLIENT} , client-other ",
            GUARD_TOOL_COMPONENT_MAP_ENV: json.dumps(mapping),
        }
    )
    assert config.auth == AuthConfig(
        issuer=ISSUER,
        audience=(WEB_CLIENT, "client-other"),
        jwks_url=JWKS_URL,
    )
    assert dict(config.tool_component_map) == mapping
    assert config.side_effecting_tools == SIDE_EFFECTING_TOOLS


def test_config__from_env_defaults_the_tool_map_when_variable_is_absent() -> None:
    config = GuardConfig.from_env(
        {
            "GALAXY_AUTH_ISSUER": ISSUER,
            "GALAXY_AUTH_JWKS_URL": JWKS_URL,
            "GALAXY_AUTH_AUDIENCE": WEB_CLIENT,
        }
    )
    assert dict(config.tool_component_map) == DEFAULT_TOOL_COMPONENT_MAP


@pytest.mark.parametrize(
    "raw",
    [
        "not-json",
        "[1, 2, 3]",
        '"just a string"',
        "{}",
        '{"listProductSpecification": ""}',
        '{"listProductSpecification": 7}',
        '{"": "product-catalog"}',
    ],
    ids=[
        "not-json",
        "array",
        "string",
        "empty-object",
        "empty-component",
        "non-string-component",
        "empty-tool-name",
    ],
)
def test_config__from_env_rejects_a_malformed_tool_map_without_echoing_values(
    raw: str,
) -> None:
    with pytest.raises(ValueError) as exc_info:
        GuardConfig.from_env(
            {
                "GALAXY_AUTH_ISSUER": ISSUER,
                "GALAXY_AUTH_JWKS_URL": JWKS_URL,
                "GALAXY_AUTH_AUDIENCE": WEB_CLIENT,
                GUARD_TOOL_COMPONENT_MAP_ENV: raw,
            }
        )
    assert GUARD_TOOL_COMPONENT_MAP_ENV in str(exc_info.value)
    assert raw not in str(exc_info.value)


def test_config__component_lookup_and_side_effect_classification() -> None:
    config = GuardConfig(
        auth=AuthConfig(issuer=ISSUER, audience=(WEB_CLIENT,), jwks_url=JWKS_URL),
        tool_component_map=dict(TOOL_MAP),
    )
    assert config.component_for("listProductSpecification") == "product-catalog"
    assert config.component_for("list_my_notifications") == "notifications"
    assert config.component_for("updateProductSpecification") == "product-catalog"
    assert config.component_for("deleteProductSpecification") == UNKNOWN_COMPONENT
    assert config.component_for(None) == UNKNOWN_COMPONENT
    assert config.is_side_effecting("updateProductSpecification") is True
    assert config.is_side_effecting("listProductSpecification") is False
    assert config.is_side_effecting("deleteProductSpecification") is False
    assert config.is_side_effecting(None) is False


# --------------------------------------------------------------------------
# Error map (design › Error model › Tool error categories)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (400, "validation_error"),
        (401, "unauthenticated"),
        (403, "authorization_denied"),
        (404, "not_found"),
        (409, "state_conflict"),
        (500, "internal"),
        (502, "internal"),
        (503, "unavailable"),
        (504, "timeout"),
        (418, "internal"),
        (599, "internal"),
        (None, "internal"),
    ],
    ids=[
        "400",
        "401",
        "403",
        "404",
        "409",
        "500",
        "502",
        "503",
        "504",
        "other",
        "unknown",
        "none",
    ],
)
def test_error_map__status_table(status: int | None, expected: str) -> None:
    assert category_for_status(status) == expected


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (TimeoutError("read timed out"), "timeout"),
        (ConnectionError("refused"), "unavailable"),
        (ValueError("boom"), "unavailable"),
    ],
    ids=["timeout", "connection", "other"],
)
def test_error_map__transport_errors_map_to_unavailable_or_timeout(
    error: BaseException, expected: str
) -> None:
    assert category_for_transport_error(error) == expected


class _ReadTimeoutError(Exception):
    """A transport error whose class name carries Timeout (e.g. httpx/requests)."""


def test_error_map__transport_timeout_detected_by_class_name() -> None:
    assert category_for_transport_error(_ReadTimeoutError("x")) == "timeout"


@pytest.mark.parametrize(
    ("message", "expected_field"),
    [
        ("Invalid value for 'limit': must be >= 1", "limit"),
        (
            "Invalid value for 'lifecycleStatus': value is not allowed",
            "lifecycleStatus",
        ),
        (
            "lifecycleStatus filter must be one of draft, test, active, retired",
            "lifecycleStatus",
        ),
        ("Unknown field 'unexpected' is not allowed", "unexpected"),
        ("Field 'key' cannot be null in a merge-patch", "key"),
        ("Unknown fields attribute 'bogus'", "bogus"),
        ("A JSON request body is required", None),
        (None, None),
    ],
    ids=[
        "invalid-value-limit",
        "invalid-value-lifecycle",
        "lifecycle-filter",
        "unknown-field",
        "field-null",
        "unknown-fields-attribute",
        "no-field-named",
        "no-message",
    ],
)
def test_error_map__validation_error_names_the_invalid_field(
    message: str | None, expected_field: str | None
) -> None:
    body = {"code": "400", "reason": "InvalidInput", "message": message}
    error = normalize_tool_error("product-catalog", 400, body)
    assert error.component == "product-catalog"
    assert error.category == "validation_error"
    assert error.reason == "InvalidInput"
    assert error.field == expected_field
    assert error.message == "product-catalog: validation_error"


@pytest.mark.parametrize(
    ("status", "body", "expected_reason", "expected_field"),
    [
        (
            400,
            {"reason": "InvalidInput", "message": "Invalid value for 'limit': 0"},
            "InvalidInput",
            "limit",
        ),
        (
            403,
            {"reason": "Forbidden", "message": "Invalid value for 'id': denied"},
            "Forbidden",
            None,
        ),
        (404, {"reason": "NotFound", "message": "no such spec"}, "NotFound", None),
        (
            409,
            {"reason": "StateConflict", "message": "Invalid value for 'x': stale"},
            "StateConflict",
            None,
        ),
        (
            401,
            {"reason": "Unauthorized", "message": "Invalid value for 'x': no"},
            None,
            None,
        ),
        (503, {"reason": "ServiceUnavailable"}, None, None),
        (504, {"reason": "Timeout"}, None, None),
        (500, {"reason": "InternalServerError"}, None, None),
        (502, {"reason": "BadGateway"}, None, None),
    ],
    ids=[
        "400",
        "403",
        "404",
        "409",
        "401",
        "503",
        "504",
        "500",
        "502",
    ],
)
def test_error_map__reason_and_field_presence_per_category(
    status: int,
    body: Mapping[str, Any],
    expected_reason: str | None,
    expected_field: str | None,
) -> None:
    error = normalize_tool_error("product-catalog", status, body)
    assert error.reason == expected_reason
    assert error.field == expected_field


def test_error_map__unavailable_timeout_and_internal_carry_no_reason_or_field() -> None:
    for status in (401, 500, 502, 503, 504, 418):
        error = normalize_tool_error(
            "product-catalog",
            status,
            {"reason": "ShouldNotLeak", "message": "Invalid value for 'limit': x"},
        )
        assert error.reason is None
        assert error.field is None
        assert error.data() == {
            "component": "product-catalog",
            "category": category_for_status(status),
        }


def test_error_map__message_is_component_colon_category_and_data_shape() -> None:
    error = ToolError(
        component="notifications",
        category="validation_error",
        reason="InvalidInput",
        field="limit",
    )
    assert error.message == "notifications: validation_error"
    assert error.data() == {
        "component": "notifications",
        "category": "validation_error",
        "reason": "InvalidInput",
        "field": "limit",
    }

    minimal = ToolError(component="product-catalog", category="unavailable")
    assert minimal.message == "product-catalog: unavailable"
    assert minimal.data() == {"component": "product-catalog", "category": "unavailable"}


def test_error_map__to_jsonrpc_error_shape_is_exact() -> None:
    error = ToolError(
        component="product-catalog", category="not_found", reason="NotFound"
    )
    body = error.to_jsonrpc_error(jsonrpc_id=7)
    assert body == {
        "jsonrpc": "2.0",
        "id": 7,
        "error": {
            "code": TOOL_ERROR_CODE,
            "message": "product-catalog: not_found",
            "data": {
                "component": "product-catalog",
                "category": "not_found",
                "reason": "NotFound",
            },
        },
    }


def test_error_map__sanitize_trims_to_300_printable_characters() -> None:
    raw = "Valid reason\x00\x07 " + "x" * 400
    cleaned = sanitize_text(raw)
    assert cleaned is not None
    assert len(cleaned) == MAX_REASON_CHARS
    assert "\x00" not in cleaned and "\x07" not in cleaned
    assert not cleaned.endswith(" ")

    assert sanitize_text("   \n\t  ") is None
    assert sanitize_text(123) is None
    assert sanitize_text(None) is None


def test_error_map__long_reason_is_trimmed_to_300_printable_characters() -> None:
    long_reason = "Reason" + "z" * 400
    error = normalize_tool_error(
        "product-catalog", 409, {"reason": long_reason, "message": None}
    )
    assert error.reason is not None
    assert len(error.reason) == MAX_REASON_CHARS
    assert error.reason.startswith("Reason")


@pytest.mark.parametrize(
    "reason",
    [
        "arn:aws:dynamodb:us-east-2:123456789012:table/x",
        "see https://internal.example/route",
        "Traceback (most recent call last)",
        "Bearer eyJhbGciOiJSUzI1NiJ9.payload.sig",
    ],
    ids=["arn", "url", "traceback", "bearer"],
)
def test_error_map__reason_with_internal_detail_is_dropped(reason: str) -> None:
    error = normalize_tool_error(
        "product-catalog", 404, {"reason": reason, "message": None}
    )
    assert error.reason is None


def test_error_map__message_text_never_leaks_into_the_error_vocabulary() -> None:
    message = (
        "Failed calling https://internal.example/secret with arn:aws:lambda:us-east-2:1:function:x "
        "Traceback (most recent call last) Bearer topsecret at 10.0.0.5"
    )
    error = normalize_tool_error(
        "product-catalog",
        400,
        {"reason": "InvalidInput", "message": message},
    )
    serialized = json.dumps(error.to_jsonrpc_error(jsonrpc_id=1))
    for forbidden in (
        "internal.example",
        "arn:aws",
        "Traceback",
        "Bearer",
        "topsecret",
        "10.0.0.5",
    ):
        assert forbidden not in serialized


def test_error_map__extracts_tmf_error_fields_from_wrapped_and_string_bodies() -> None:
    # JSON-RPC error wrapper carrying the TMF error in error.data.
    wrapped = {
        "jsonrpc": "2.0",
        "id": 1,
        "error": {
            "code": -32603,
            "message": "target failed",
            "data": {
                "reason": "StateConflict",
                "message": "Invalid value for 'lifecycleStatus': stale version",
            },
        },
    }
    error = normalize_tool_error("product-catalog", 409, wrapped)
    assert error.category == "state_conflict"
    assert error.reason == "StateConflict"

    # Body delivered as a JSON string (e.g. from a gateway pass-through).
    as_string = json.dumps(
        {
            "reason": "InvalidInput",
            "message": "Invalid value for 'limit': must be >= 1",
        }
    )
    from_string = normalize_tool_error("product-catalog", 400, as_string)
    assert from_string.reason == "InvalidInput"
    assert from_string.field == "limit"

    # Unparseable body: category from status, no reason or field.
    broken = normalize_tool_error("product-catalog", 400, "{not-json")
    assert broken.category == "validation_error"
    assert broken.reason is None and broken.field is None


def test_error_map__normalizing_an_already_normalized_error_is_idempotent() -> None:
    first = normalize_tool_error(
        "product-catalog",
        400,
        {"reason": "InvalidInput", "message": "Invalid value for 'limit': 0"},
    )
    body = first.to_jsonrpc_error(jsonrpc_id=1)
    second = normalize_tool_error("product-catalog", 400, body)
    assert second == first


# --------------------------------------------------------------------------
# Interceptor contract helpers (design › Interceptor contract)
# --------------------------------------------------------------------------


def _tools_call_event(
    *,
    tool: str,
    arguments: Mapping[str, Any] | None = None,
    headers: Mapping[str, Any] | None = None,
    jsonrpc_id: Any = 7,
) -> dict[str, Any]:
    body = {
        "jsonrpc": "2.0",
        "id": jsonrpc_id,
        "method": "tools/call",
        "params": {"name": tool, "arguments": dict(arguments or {})},
    }
    gateway_request: dict[str, Any] = {
        "path": "/mcp",
        "httpMethod": "POST",
        "body": body,
    }
    if headers is not None:
        gateway_request["headers"] = dict(headers)
    return {
        "interceptorInputVersion": "1.0",
        "mcp": {
            "rawGatewayRequest": {"body": json.dumps(body)},
            "gatewayRequest": gateway_request,
        },
    }


def _non_tools_call_event(
    method: str,
    *,
    headers: Mapping[str, Any] | None = None,
    jsonrpc_id: Any = 7,
) -> dict[str, Any]:
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": jsonrpc_id, "method": method}
    gateway_request: dict[str, Any] = {
        "path": "/mcp",
        "httpMethod": "POST",
        "body": body,
    }
    if headers is not None:
        gateway_request["headers"] = dict(headers)
    return {
        "interceptorInputVersion": "1.0",
        "mcp": {
            "rawGatewayRequest": {"body": json.dumps(body)},
            "gatewayRequest": gateway_request,
        },
    }


def _response_event(
    *,
    tool: str,
    status: int,
    body: Any,
    jsonrpc_id: Any = 7,
    request_headers: Mapping[str, Any] | None = None,
    response_headers: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    gateway_request: dict[str, Any] = {
        "path": "/mcp",
        "httpMethod": "POST",
        "body": {
            "jsonrpc": "2.0",
            "id": jsonrpc_id,
            "method": "tools/call",
            "params": {"name": tool, "arguments": {}},
        },
    }
    if request_headers is not None:
        gateway_request["headers"] = dict(request_headers)
    gateway_response: dict[str, Any] = {"statusCode": status, "body": body}
    if response_headers is not None:
        gateway_response["headers"] = dict(response_headers)
    return {
        "interceptorInputVersion": "1.0",
        "mcp": {
            "rawGatewayRequest": {"body": "{}"},
            "gatewayRequest": gateway_request,
            "gatewayResponse": gateway_response,
        },
    }


def _valid_headers(token: str, **extra: Any) -> dict[str, Any]:
    headers: dict[str, Any] = {
        CALLER_TOKEN_HEADER: token,
        CORRELATION_ID_HEADER: CORRELATION_ID,
    }
    headers.update(extra)
    return headers


def _jsonrpc_error(
    *,
    jsonrpc_id: Any,
    code: int,
    message: str,
    data: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": jsonrpc_id,
        "error": {"code": code, "message": message, "data": dict(data)},
    }


def _refusal_output(jsonrpc_id: Any) -> dict[str, Any]:
    return {
        "interceptorOutputVersion": "1.0",
        "mcp": {
            "transformedGatewayResponse": {
                "statusCode": 401,
                "body": _jsonrpc_error(
                    jsonrpc_id=jsonrpc_id,
                    code=REFUSAL_CODE,
                    message=REFUSAL_MESSAGE,
                    data={"category": NO_ACTING_USER},
                ),
            }
        },
    }


def _invalid_request_output(jsonrpc_id: Any) -> dict[str, Any]:
    return {
        "interceptorOutputVersion": "1.0",
        "mcp": {
            "transformedGatewayResponse": {
                "statusCode": 400,
                "body": _jsonrpc_error(
                    jsonrpc_id=jsonrpc_id,
                    code=INVALID_REQUEST_CODE,
                    message="invalid request",
                    data={"category": INVALID_REQUEST},
                ),
            }
        },
    }


def _unknown_tool_output(jsonrpc_id: Any, tool: str) -> dict[str, Any]:
    return {
        "interceptorOutputVersion": "1.0",
        "mcp": {
            "transformedGatewayResponse": {
                "statusCode": 404,
                "body": _jsonrpc_error(
                    jsonrpc_id=jsonrpc_id,
                    code=UNKNOWN_TOOL_CODE,
                    message=f"unknown tool: {tool}",
                    data={"category": UNKNOWN_TOOL},
                ),
            }
        },
    }


def _tool_error_body(
    *,
    jsonrpc_id: Any,
    component: str,
    category: str,
    reason: str | None = None,
    field: str | None = None,
) -> dict[str, Any]:
    data: dict[str, str] = {"component": component, "category": category}
    if reason is not None:
        data["reason"] = reason
    if field is not None:
        data["field"] = field
    return _jsonrpc_error(
        jsonrpc_id=jsonrpc_id,
        code=TOOL_ERROR_CODE,
        message=f"{component}: {category}",
        data=data,
    )


# --------------------------------------------------------------------------
# REQUEST interception (H-1, S-4, VI-1)
# --------------------------------------------------------------------------


def test_interceptor__request_read_tool_forwarding_shape_is_exact(guard: Any) -> None:
    token = _user_token(guard)
    m2m_bearer = "m2m-bearer-must-never-be-forwarded"
    event = _tools_call_event(
        tool="listProductSpecification",
        arguments={"lifecycleStatus": "active"},
        headers=_valid_headers(token, **{AUTHORIZATION_HEADER: f"Bearer {m2m_bearer}"}),
    )
    original_body = json.loads(json.dumps(event["mcp"]["gatewayRequest"]["body"]))

    output = handle_request_interception(event, config=guard.config)

    assert output == {
        "interceptorOutputVersion": "1.0",
        "mcp": {
            "transformedGatewayRequest": {
                "headers": {
                    "Authorization": f"Bearer {token}",
                    "X-Correlation-Id": CORRELATION_ID,
                },
                "body": event["mcp"]["gatewayRequest"]["body"],
            }
        },
    }
    headers = output["mcp"]["transformedGatewayRequest"]["headers"]
    assert set(headers) == {AUTHORIZATION_HEADER, CORRELATION_ID_HEADER}
    assert headers[AUTHORIZATION_HEADER] == f"Bearer {token}"
    assert headers[AUTHORIZATION_HEADER] != f"Bearer {m2m_bearer}"
    assert CALLER_TOKEN_HEADER not in headers
    assert IDEMPOTENCY_SOURCE_HEADER not in headers
    assert IDEMPOTENCY_TARGET_HEADER not in headers
    assert output["mcp"]["transformedGatewayRequest"]["body"] == original_body
    assert m2m_bearer not in json.dumps(output)


def test_interceptor__request_side_effecting_tool_copies_idempotency_key_for_it_only(
    guard: Any,
) -> None:
    token = _user_token(guard)
    event = _tools_call_event(
        tool="updateProductSpecification",
        arguments={"id": "ps-1", "body": {"lifecycleStatus": "active"}},
        headers=_valid_headers(token, **{IDEMPOTENCY_SOURCE_HEADER: IDEMPOTENCY_KEY}),
    )

    output = handle_request_interception(event, config=guard.config)

    headers = output["mcp"]["transformedGatewayRequest"]["headers"]
    assert headers == {
        "Authorization": f"Bearer {token}",
        "X-Correlation-Id": CORRELATION_ID,
        "Idempotency-Key": IDEMPOTENCY_KEY,
    }
    assert set(headers) == {
        AUTHORIZATION_HEADER,
        CORRELATION_ID_HEADER,
        IDEMPOTENCY_TARGET_HEADER,
    }
    assert IDEMPOTENCY_SOURCE_HEADER not in headers
    assert CALLER_TOKEN_HEADER not in headers
    assert (
        output["mcp"]["transformedGatewayRequest"]["body"]
        == (event["mcp"]["gatewayRequest"]["body"])
    )


def test_interceptor__request_read_tool_drops_a_valid_idempotency_key_header(
    guard: Any,
) -> None:
    token = _user_token(guard)
    event = _tools_call_event(
        tool="getProductSpecification",
        arguments={"id": "ps-1"},
        headers=_valid_headers(token, **{IDEMPOTENCY_SOURCE_HEADER: IDEMPOTENCY_KEY}),
    )
    output = handle_request_interception(event, config=guard.config)
    assert output["mcp"]["transformedGatewayRequest"]["headers"] == {
        "Authorization": f"Bearer {token}",
        "X-Correlation-Id": CORRELATION_ID,
    }
    assert IDEMPOTENCY_KEY not in json.dumps(output)


def test_interceptor__request_caller_token_accepts_a_bearer_prefix(guard: Any) -> None:
    token = _user_token(guard)
    event = _tools_call_event(
        tool="listProductSpecification",
        headers=_valid_headers(f"Bearer {token}"),
    )
    output = handle_request_interception(event, config=guard.config)
    assert output["mcp"]["transformedGatewayRequest"]["headers"] == {
        "Authorization": f"Bearer {token}",
        "X-Correlation-Id": CORRELATION_ID,
    }


def test_interceptor__request_header_lookup_is_case_insensitive(guard: Any) -> None:
    token = _user_token(guard)
    event = _tools_call_event(
        tool="updateProductSpecification",
        headers={
            "x-galaxy-caller-token": token,
            "x-correlation-id": CORRELATION_ID,
            "x-galaxy-idempotency-key": IDEMPOTENCY_KEY,
        },
    )
    output = handle_request_interception(event, config=guard.config)
    assert output["mcp"]["transformedGatewayRequest"]["headers"] == {
        "Authorization": f"Bearer {token}",
        "X-Correlation-Id": CORRELATION_ID,
        "Idempotency-Key": IDEMPOTENCY_KEY,
    }


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("Bearer token-value", "token-value"),
        ("bearer token-value", "token-value"),
        ("Bearer   token-value  ", "token-value"),
        ("token-value", "token-value"),
        ("Bearer ", None),
        ("", None),
        (None, None),
    ],
    ids=[
        "bearer",
        "lowercase-scheme",
        "extra-whitespace",
        "raw",
        "empty-bearer",
        "empty",
        "none",
    ],
)
def test_interceptor__extract_caller_token_rules(
    header: str | None, expected: str | None
) -> None:
    assert extract_caller_token(header) == expected
    # Same bearer semantics as the shared auth helper for the Bearer form.
    if header and header.lower().startswith("bearer"):
        assert extract_caller_token(header) == extract_bearer_token(header)


def test_interceptor__request_missing_caller_token_returns_the_exact_401_refusal(
    guard: Any,
) -> None:
    event = _tools_call_event(
        tool="listProductSpecification",
        headers={CORRELATION_ID_HEADER: CORRELATION_ID},
    )
    assert handle_request_interception(event, config=guard.config) == _refusal_output(7)


def _invalid_caller_token_builders() -> list[tuple[str, Callable[[Any], str]]]:
    def bad_signature(guard: Any) -> str:
        return _sign(_user_claims(), guard.other_private_pem)

    def wrong_issuer(guard: Any) -> str:
        return _user_token(guard, iss="https://evil.example/pool")

    def wrong_audience(guard: Any) -> str:
        return _user_token(guard, aud="other-client", client_id="other-client")

    def expired(guard: Any) -> str:
        return _user_token(guard, exp=int(time.time()) - 100)

    def not_yet_valid(guard: Any) -> str:
        return _user_token(guard, nbf=int(time.time()) + 3600)

    def id_token(guard: Any) -> str:
        return _user_token(guard, token_use="id")

    def client_kind_with_web_audience(guard: Any) -> str:
        # sub == client_id (the deterministic kind rule) with the web audience:
        # verifies as a Client, refused as no acting user.
        return _user_token(guard, sub=WEB_CLIENT, client_id=WEB_CLIENT, aud=WEB_CLIENT)

    def runtime_m2m_token(guard: Any) -> str:
        return _sign(_m2m_claims(), guard.private_pem)

    def missing_sub(guard: Any) -> str:
        claims = _user_claims()
        claims.pop("sub")
        return _sign(claims, guard.private_pem)

    return [
        ("bad-signature", bad_signature),
        ("wrong-issuer", wrong_issuer),
        ("wrong-audience", wrong_audience),
        ("expired", expired),
        ("not-yet-valid", not_yet_valid),
        ("id-token", id_token),
        ("client-kind", client_kind_with_web_audience),
        ("runtime-m2m", runtime_m2m_token),
        ("missing-sub", missing_sub),
    ]


INVALID_CALLER_TOKEN_BUILDERS = _invalid_caller_token_builders()


@pytest.mark.parametrize(
    "builder",
    [builder for _, builder in INVALID_CALLER_TOKEN_BUILDERS],
    ids=[case for case, _ in INVALID_CALLER_TOKEN_BUILDERS],
)
def test_interceptor__request_refuses_an_invalid_or_client_caller(
    guard: Any, builder: Callable[[Any], str]
) -> None:
    token = builder(guard)
    event = _tools_call_event(
        tool="updateProductSpecification",
        headers=_valid_headers(token, **{IDEMPOTENCY_SOURCE_HEADER: IDEMPOTENCY_KEY}),
    )
    output = handle_request_interception(event, config=guard.config)
    assert output == _refusal_output(7)
    assert token not in json.dumps(output)


@pytest.mark.parametrize(
    "correlation_header",
    [
        {"X-Correlation-Id": "corr with space"},
        {"X-Correlation-Id": "corr!bad"},
        {"X-Correlation-Id": "x" * 129},
        {"X-Correlation-Id": ""},
        {"X-Correlation-Id": 42},
    ],
    ids=["space", "charset", "too-long", "empty", "non-string"],
)
def test_interceptor__request_malformed_correlation_id_is_invalid_request(
    guard: Any, correlation_header: dict[str, Any]
) -> None:
    token = _user_token(guard)
    event = _tools_call_event(
        tool="listProductSpecification",
        headers={CALLER_TOKEN_HEADER: token, **correlation_header},
    )
    output = handle_request_interception(event, config=guard.config)
    assert output == _invalid_request_output(7)


def test_interceptor__request_missing_correlation_id_is_invalid_request(
    guard: Any,
) -> None:
    token = _user_token(guard)
    event = _tools_call_event(
        tool="listProductSpecification",
        headers={CALLER_TOKEN_HEADER: token},
    )
    assert handle_request_interception(
        event, config=guard.config
    ) == _invalid_request_output(7)


@pytest.mark.parametrize(
    ("tool", "requires_idempotency"),
    [
        ("updateProductSpecification", True),
        ("listProductSpecification", False),
    ],
    ids=["side-effecting", "read"],
)
@pytest.mark.parametrize(
    "bad_key",
    ["idem with space", "idem!bad", "x" * 129, "", 42],
    ids=["space", "charset", "too-long", "empty", "non-string"],
)
def test_interceptor__request_malformed_idempotency_key_is_invalid_request(
    guard: Any, tool: str, requires_idempotency: bool, bad_key: Any
) -> None:
    token = _user_token(guard)
    event = _tools_call_event(
        tool=tool,
        headers=_valid_headers(token, **{IDEMPOTENCY_SOURCE_HEADER: bad_key}),
    )
    assert handle_request_interception(event, config=guard.config) == (
        _invalid_request_output(7)
    )


def test_interceptor__request_side_effecting_tool_without_idempotency_key_is_refused(
    guard: Any,
) -> None:
    token = _user_token(guard)
    event = _tools_call_event(
        tool="updateProductSpecification",
        headers=_valid_headers(token),
    )
    assert handle_request_interception(event, config=guard.config) == (
        _invalid_request_output(7)
    )


def test_interceptor__request_unknown_tool_is_refused_naming_it(guard: Any) -> None:
    token = _user_token(guard)
    event = _tools_call_event(
        tool="deleteProductSpecification",
        headers=_valid_headers(token),
    )
    output = handle_request_interception(event, config=guard.config)
    assert output == _unknown_tool_output(7, "deleteProductSpecification")
    assert "Authorization" not in output["mcp"]["transformedGatewayResponse"]


@pytest.mark.parametrize(
    "params",
    [
        None,
        {},
        {"name": 42, "arguments": {}},
        {"name": "", "arguments": {}},
        {"name": "bad name!", "arguments": {}},
        "not-a-mapping",
    ],
    ids=[
        "missing-params",
        "missing-name",
        "non-string-name",
        "empty-name",
        "bad-chars",
        "params-not-mapping",
    ],
)
def test_interceptor__request_malformed_tool_call_is_invalid_request(
    guard: Any, params: Any
) -> None:
    token = _user_token(guard)
    body: dict[str, Any] = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
    }
    if params is not None:
        body["params"] = params
    event = {
        "interceptorInputVersion": "1.0",
        "mcp": {
            "rawGatewayRequest": {"body": json.dumps(body)},
            "gatewayRequest": {
                "path": "/mcp",
                "httpMethod": "POST",
                "headers": _valid_headers(token),
                "body": body,
            },
        },
    }
    assert handle_request_interception(event, config=guard.config) == (
        _invalid_request_output(7)
    )


@pytest.mark.parametrize("method", ["tools/list", "initialize", "ping"])
def test_interceptor__request_non_tools_call_methods_pass_through_unchanged(
    guard: Any, method: str
) -> None:
    event = _non_tools_call_event(method)
    body = event["mcp"]["gatewayRequest"]["body"]
    output = handle_request_interception(event, config=guard.config)
    assert output == {
        "interceptorOutputVersion": "1.0",
        "mcp": {"transformedGatewayRequest": {"body": body}},
    }


def test_interceptor__request_non_tools_call_ignores_caller_and_correlation_headers(
    guard: Any,
) -> None:
    token = _user_token(guard)
    event = _non_tools_call_event(
        "tools/list",
        headers=_valid_headers(token, **{IDEMPOTENCY_SOURCE_HEADER: IDEMPOTENCY_KEY}),
    )
    body = event["mcp"]["gatewayRequest"]["body"]
    output = handle_request_interception(event, config=guard.config)
    assert output == {
        "interceptorOutputVersion": "1.0",
        "mcp": {"transformedGatewayRequest": {"body": body}},
    }
    assert token not in json.dumps(output)


@pytest.mark.parametrize(
    ("event", "expected_id"),
    [
        ({}, None),
        ({"mcp": None}, None),
        ({"mcp": {}}, None),
        ({"mcp": {"gatewayRequest": "not-a-mapping"}}, None),
        ({"mcp": {"gatewayRequest": {"body": "not-a-mapping"}}}, None),
        (
            {
                "mcp": {
                    "gatewayRequest": {
                        "body": {"jsonrpc": "2.0", "id": 9},
                    }
                }
            },
            9,
        ),
        (
            {
                "mcp": {
                    "gatewayRequest": {
                        "body": {"jsonrpc": "2.0", "id": 9, "method": 42},
                    }
                }
            },
            9,
        ),
    ],
    ids=[
        "empty-event",
        "null-mcp",
        "empty-mcp",
        "request-not-mapping",
        "body-not-mapping",
        "missing-method",
        "non-string-method",
    ],
)
def test_interceptor__request_malformed_event_fails_closed(
    guard: Any, event: dict[str, Any], expected_id: Any
) -> None:
    assert handle_request_interception(event, config=guard.config) == (
        _invalid_request_output(expected_id)
    )


# --------------------------------------------------------------------------
# RESPONSE interception (design › Interceptor contract › RESPONSE output)
# --------------------------------------------------------------------------


def test_interceptor__response_success_passes_the_original_body_through(
    guard: Any,
) -> None:
    result_body: dict[str, Any] = {
        "jsonrpc": "2.0",
        "id": 7,
        "result": {"content": [{"type": "text", "text": "ps-2 is active"}]},
    }
    event = _response_event(
        tool="listProductSpecification",
        status=200,
        body=result_body,
        response_headers={
            "x-internal-hop": "header-sentinel-value",
            "Authorization": "Bearer target-token-sentinel",
        },
        request_headers=_valid_headers("caller-token-sentinel"),
    )

    output = handle_response_interception(event, config=guard.config)

    assert output == {
        "interceptorOutputVersion": "1.0",
        "mcp": {"transformedGatewayResponse": {"statusCode": 200, "body": result_body}},
    }
    serialized = json.dumps(output)
    assert "header-sentinel-value" not in serialized
    assert "target-token-sentinel" not in serialized
    assert "caller-token-sentinel" not in serialized


@pytest.mark.parametrize(
    ("status", "body", "category", "reason", "field"),
    [
        (
            400,
            {
                "reason": "InvalidInput",
                "message": "Invalid value for 'limit': must be >= 1",
            },
            "validation_error",
            "InvalidInput",
            "limit",
        ),
        (
            400,
            {
                "reason": "InvalidInput",
                "message": "lifecycleStatus filter must be one of draft, test, active, retired",
            },
            "validation_error",
            "InvalidInput",
            "lifecycleStatus",
        ),
        (400, {"reason": "InvalidInput"}, "validation_error", "InvalidInput", None),
        (
            401,
            {"reason": "Unauthorized", "message": "Invalid value for 'x': no"},
            "unauthenticated",
            None,
            None,
        ),
        (
            403,
            {"reason": "Forbidden", "message": "Invalid value for 'id': denied"},
            "authorization_denied",
            "Forbidden",
            None,
        ),
        (
            404,
            {"reason": "NotFound", "message": "no such spec"},
            "not_found",
            "NotFound",
            None,
        ),
        (
            409,
            {"reason": "StateConflict", "message": "Invalid value for 'x': stale"},
            "state_conflict",
            "StateConflict",
            None,
        ),
        (500, {"reason": "InternalServerError"}, "internal", None, None),
        (502, {"reason": "BadGateway"}, "internal", None, None),
        (503, {"reason": "ServiceUnavailable"}, "unavailable", None, None),
        (504, {"reason": "Timeout"}, "timeout", None, None),
        (418, {"reason": "Teapot"}, "internal", None, None),
    ],
    ids=[
        "400-limit",
        "400-lifecycleStatus",
        "400-no-field",
        "401",
        "403",
        "404",
        "409",
        "500",
        "502",
        "503",
        "504",
        "other",
    ],
)
def test_interceptor__response_maps_component_statuses_to_the_error_vocabulary(
    guard: Any,
    status: int,
    body: Mapping[str, Any],
    category: str,
    reason: str | None,
    field: str | None,
) -> None:
    event = _response_event(
        tool="listProductSpecification",
        status=status,
        body=body,
        jsonrpc_id=11,
        response_headers={"x-internal-hop": "header-sentinel"},
    )

    output = handle_response_interception(event, config=guard.config)

    assert output == {
        "interceptorOutputVersion": "1.0",
        "mcp": {
            "transformedGatewayResponse": {
                "statusCode": status,
                "body": _tool_error_body(
                    jsonrpc_id=11,
                    component="product-catalog",
                    category=category,
                    reason=reason,
                    field=field,
                ),
            }
        },
    }
    assert "header-sentinel" not in json.dumps(output)


def test_interceptor__response_names_the_component_from_the_tool_map(
    guard: Any,
) -> None:
    event = _response_event(
        tool="list_my_notifications",
        status=503,
        body={"reason": "ServiceUnavailable"},
        jsonrpc_id=3,
    )
    output = handle_response_interception(event, config=guard.config)
    assert output["mcp"]["transformedGatewayResponse"]["body"] == _tool_error_body(
        jsonrpc_id=3,
        component="notifications",
        category="unavailable",
    )


def test_interceptor__response_for_an_unmapped_tool_uses_the_unknown_component(
    guard: Any,
) -> None:
    event = _response_event(
        tool="mysteryTool", status=500, body={"reason": "InternalServerError"}
    )
    output = handle_response_interception(event, config=guard.config)
    body = output["mcp"]["transformedGatewayResponse"]["body"]
    assert body["error"]["message"] == "unknown: internal"
    assert body["error"]["data"] == {"component": "unknown", "category": "internal"}


@pytest.mark.parametrize(
    ("status", "category", "code"),
    [
        (401, NO_ACTING_USER, REFUSAL_CODE),
        (400, INVALID_REQUEST, INVALID_REQUEST_CODE),
        (404, UNKNOWN_TOOL, UNKNOWN_TOOL_CODE),
    ],
    ids=["no-acting-user", "invalid-request", "unknown-tool"],
)
def test_interceptor__response_leaves_a_guard_short_circuit_refusal_unchanged(
    guard: Any, status: int, category: str, code: int
) -> None:
    refusal_body = _jsonrpc_error(
        jsonrpc_id=7,
        code=code,
        message="guard refusal",
        data={"category": category},
    )
    event = _response_event(
        tool="listProductSpecification",
        status=status,
        body=refusal_body,
        response_headers={"x-internal-hop": "header-sentinel"},
    )

    output = handle_response_interception(event, config=guard.config)

    assert output == {
        "interceptorOutputVersion": "1.0",
        "mcp": {
            "transformedGatewayResponse": {
                "statusCode": status,
                "body": refusal_body,
            }
        },
    }


def test_interceptor__response_with_a_2xx_status_and_error_body_normalizes_to_internal(
    guard: Any,
) -> None:
    error_body = _jsonrpc_error(
        jsonrpc_id=7,
        code=-32603,
        message="gateway swallowed a target failure",
        data={"detail": "should not survive"},
    )
    event = _response_event(
        tool="listProductSpecification", status=200, body=error_body
    )

    output = handle_response_interception(event, config=guard.config)

    assert output == {
        "interceptorOutputVersion": "1.0",
        "mcp": {
            "transformedGatewayResponse": {
                "statusCode": 200,
                "body": _tool_error_body(
                    jsonrpc_id=7, component="product-catalog", category="internal"
                ),
            }
        },
    }


def test_interceptor__response_normalizes_a_jsonrpc_wrapped_tmf_error(
    guard: Any,
) -> None:
    wrapped = _jsonrpc_error(
        jsonrpc_id=7,
        code=-32603,
        message="target error body",
        data={
            "reason": "StateConflict",
            "message": "Invalid value for 'lifecycleStatus': stale version",
        },
    )
    event = _response_event(
        tool="updateProductSpecification", status=409, body=wrapped, jsonrpc_id=12
    )

    output = handle_response_interception(event, config=guard.config)

    assert output["mcp"]["transformedGatewayResponse"]["body"] == _tool_error_body(
        jsonrpc_id=12,
        component="product-catalog",
        category="state_conflict",
        reason="StateConflict",
    )


def test_interceptor__response_error_drops_internal_detail_and_trims_the_reason(
    guard: Any,
) -> None:
    body = {
        "reason": "R" * 500,
        "message": (
            "Failed at https://internal.example/route with arn:aws:lambda:us-east-2:900:function:f "
            "Traceback (most recent call last) Bearer secret-token-value"
        ),
    }
    event = _response_event(tool="listProductSpecification", status=404, body=body)

    output = handle_response_interception(event, config=guard.config)

    error = output["mcp"]["transformedGatewayResponse"]["body"]["error"]
    assert error["message"] == "product-catalog: not_found"
    assert error["data"]["reason"] == "R" * MAX_REASON_CHARS
    serialized = json.dumps(output)
    for forbidden in (
        "internal.example",
        "arn:aws",
        "Traceback",
        "Bearer",
        "secret-token-value",
    ):
        assert forbidden not in serialized


def test_interceptor__response_error_wrapper_never_copies_target_error_text(
    guard: Any,
) -> None:
    wrapped = _jsonrpc_error(
        jsonrpc_id=7,
        code=-32603,
        message="Failed at https://internal.example/route arn:aws:s3:::bucket Traceback Bearer x",
        data={
            "reason": "InvalidInput",
            "message": "Invalid value for 'limit': must be >= 1",
        },
    )
    event = _response_event(tool="listProductSpecification", status=400, body=wrapped)
    output = handle_response_interception(event, config=guard.config)
    serialized = json.dumps(output)
    for forbidden in ("internal.example", "arn:aws", "Traceback", "Bearer "):
        assert forbidden not in serialized
    assert output["mcp"]["transformedGatewayResponse"]["body"] == _tool_error_body(
        jsonrpc_id=7,
        component="product-catalog",
        category="validation_error",
        reason="InvalidInput",
        field="limit",
    )


@pytest.mark.parametrize(
    "event",
    [
        {"mcp": {"gatewayResponse": "not-a-mapping"}},
        {
            "mcp": {
                "gatewayRequest": "not-a-mapping",
                "gatewayResponse": "not-a-mapping",
            }
        },
    ],
    ids=["response-not-mapping", "both-not-mapping"],
)
def test_interceptor__response_malformed_event_fails_closed(
    guard: Any, event: dict[str, Any]
) -> None:
    assert intercept(event, config=guard.config) == _invalid_request_output(None)


def test_interceptor__dispatches_request_and_response_events(guard: Any) -> None:
    token = _user_token(guard)
    request_event = _tools_call_event(
        tool="listProductSpecification",
        headers=_valid_headers(token),
    )
    response_event = _response_event(
        tool="listProductSpecification",
        status=200,
        body={"jsonrpc": "2.0", "id": 7, "result": {"content": []}},
    )

    request_output = intercept(request_event, config=guard.config)
    response_output = intercept(response_event, config=guard.config)

    assert "transformedGatewayRequest" in request_output["mcp"]
    assert "transformedGatewayResponse" in response_output["mcp"]
    assert request_output == handle_request_interception(
        request_event, config=guard.config
    )
    assert response_output == handle_response_interception(
        response_event, config=guard.config
    )


def test_interceptor__is_stateless_and_idempotent(guard: Any) -> None:
    token = _user_token(guard)
    event = _tools_call_event(
        tool="updateProductSpecification",
        headers=_valid_headers(token, **{IDEMPOTENCY_SOURCE_HEADER: IDEMPOTENCY_KEY}),
    )
    first = handle_request_interception(event, config=guard.config)
    second = handle_request_interception(event, config=guard.config)
    assert first == second

    refusal_event = _tools_call_event(tool="listProductSpecification", headers={})
    assert handle_request_interception(refusal_event, config=guard.config) == (
        _refusal_output(7)
    )
    assert handle_request_interception(event, config=guard.config) == first


# --------------------------------------------------------------------------
# Lambda handler: dispatch, environment config, logging hygiene (H-4, A-1)
# --------------------------------------------------------------------------


class _LogCapture(logging.Handler):
    """Captures records emitted through the Powertools logger handler."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def guard_logs() -> Iterator[_LogCapture]:
    capture = _LogCapture()
    handler._logger.addHandler(capture)
    try:
        yield capture
    finally:
        handler._logger.removeHandler(capture)


@pytest.fixture
def handler_env(monkeypatch: pytest.MonkeyPatch, guard: Any) -> Any:
    """Guard Lambda environment (non-secret only) with a primed JWKS resolver."""
    monkeypatch.setenv("GALAXY_AUTH_ISSUER", ISSUER)
    monkeypatch.setenv("GALAXY_AUTH_JWKS_URL", JWKS_URL)
    monkeypatch.setenv("GALAXY_AUTH_AUDIENCE", WEB_CLIENT)
    monkeypatch.delenv(GUARD_TOOL_COMPONENT_MAP_ENV, raising=False)
    monkeypatch.delenv("POWERTOOLS_SERVICE_NAME", raising=False)
    return guard


def test_handler__lambda_handler_serves_request_and_response_interception(
    handler_env: Any, guard: Any
) -> None:
    token = _user_token(guard)
    request_event = _tools_call_event(
        tool="updateProductSpecification",
        arguments={"id": "ps-1", "body": {"lifecycleStatus": "active"}},
        headers=_valid_headers(token, **{IDEMPOTENCY_SOURCE_HEADER: IDEMPOTENCY_KEY}),
    )

    output = lambda_handler(request_event, None)

    assert output == {
        "interceptorOutputVersion": "1.0",
        "mcp": {
            "transformedGatewayRequest": {
                "headers": {
                    "Authorization": f"Bearer {token}",
                    "X-Correlation-Id": CORRELATION_ID,
                    "Idempotency-Key": IDEMPOTENCY_KEY,
                },
                "body": request_event["mcp"]["gatewayRequest"]["body"],
            }
        },
    }
    assert lambda_handler(request_event, None) == output

    response_event = _response_event(
        tool="listProductSpecification",
        status=503,
        body={"reason": "ServiceUnavailable"},
        jsonrpc_id=5,
    )
    response_output = lambda_handler(response_event, None)
    assert response_output["mcp"]["transformedGatewayResponse"]["statusCode"] == 503
    assert response_output["mcp"]["transformedGatewayResponse"]["body"]["error"] == {
        "code": -32000,
        "message": "product-catalog: unavailable",
        "data": {"component": "product-catalog", "category": "unavailable"},
    }


def test_handler__lambda_handler_reads_the_tool_map_from_the_environment(
    handler_env: Any, guard: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        GUARD_TOOL_COMPONENT_MAP_ENV,
        json.dumps({"list_my_notifications": "notifications"}),
    )
    token = _user_token(guard)

    refused = lambda_handler(
        _tools_call_event(
            tool="listProductSpecification", headers=_valid_headers(token)
        ),
        None,
    )
    assert refused == _unknown_tool_output(7, "listProductSpecification")

    allowed = lambda_handler(
        _tools_call_event(tool="list_my_notifications", headers=_valid_headers(token)),
        None,
    )
    assert allowed["mcp"]["transformedGatewayRequest"]["headers"] == {
        "Authorization": f"Bearer {token}",
        "X-Correlation-Id": CORRELATION_ID,
    }


def test_handler__refuses_a_missing_caller_token_through_the_lambda_handler(
    handler_env: Any, guard: Any
) -> None:
    event = _tools_call_event(
        tool="listProductSpecification",
        headers={CORRELATION_ID_HEADER: CORRELATION_ID},
    )
    assert lambda_handler(event, None) == _refusal_output(7)


def test_handler__logs_only_method_tool_component_category_and_correlation(
    handler_env: Any,
    guard: Any,
    guard_logs: _LogCapture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    token = _user_token(guard)
    body_sentinel = "body-sentinel-value"
    header_sentinel = "header-sentinel-value"
    target_header_sentinel = "target-header-sentinel"
    response_body_sentinel = "response-body-sentinel https://internal.example/route"

    request_event = _tools_call_event(
        tool="updateProductSpecification",
        arguments={"id": "ps-1", "body": {"lifecycleStatus": body_sentinel}},
        headers=_valid_headers(
            token,
            **{
                IDEMPOTENCY_SOURCE_HEADER: IDEMPOTENCY_KEY,
                "X-Internal-Hop": header_sentinel,
            },
        ),
    )
    refusal_event = _tools_call_event(
        tool="listProductSpecification",
        headers={CORRELATION_ID_HEADER: CORRELATION_ID},
    )
    response_event = _response_event(
        tool="listProductSpecification",
        status=503,
        body={"reason": "ServiceUnavailable", "message": response_body_sentinel},
        request_headers=_valid_headers(token),
        response_headers={"x-internal-hop": target_header_sentinel},
    )

    with caplog.at_level(logging.DEBUG):
        lambda_handler(request_event, None)
        lambda_handler(refusal_event, None)
        lambda_handler(response_event, None)

    sentinels = (
        token,
        "Bearer",
        body_sentinel,
        header_sentinel,
        target_header_sentinel,
        response_body_sentinel,
        "internal.example",
    )
    # caplog sentinel (H-4 / advisory A-1): no header, token or body value
    # appears in any guard log record or the captured log text.
    caplog_records = [
        record
        for record in caplog.records
        if record.getMessage() == "gateway_guard_interception"
    ]
    assert len(caplog_records) == 3
    for sentinel in sentinels:
        assert sentinel not in caplog.text
        for caplog_record in caplog_records:
            assert sentinel not in str(caplog_record.__dict__)

    assert len(guard_logs.records) == 3
    assert all(record.levelno == logging.INFO for record in guard_logs.records)

    allowed_extra_keys = {
        "mcp_method",
        "tool",
        "component",
        "category",
        "correlation_id",
    }
    builtin_keys = set(
        logging.LogRecord("", logging.INFO, "", 0, "", (), None).__dict__
    ) | {"message"}
    record_dicts = [record.__dict__ for record in guard_logs.records]
    for record in guard_logs.records:
        assert record.getMessage() == "gateway_guard_interception"
        extra_keys = set(record.__dict__) - builtin_keys
        assert extra_keys == allowed_extra_keys

    for record_dict in record_dicts:
        text = str(record_dict)
        assert token not in text
        assert "Bearer" not in text
        assert body_sentinel not in text
        assert header_sentinel not in text
        assert target_header_sentinel not in text
        assert response_body_sentinel not in text
        assert "internal.example" not in text

    request_record, refusal_record, response_record = guard_logs.records
    assert request_record.mcp_method == "tools/call"  # type: ignore[attr-defined]
    assert request_record.tool == "updateProductSpecification"  # type: ignore[attr-defined]
    assert request_record.component == "product-catalog"  # type: ignore[attr-defined]
    assert request_record.category == "ok"  # type: ignore[attr-defined]
    assert request_record.correlation_id == CORRELATION_ID  # type: ignore[attr-defined]

    assert refusal_record.tool == "listProductSpecification"  # type: ignore[attr-defined]
    assert refusal_record.component == "product-catalog"  # type: ignore[attr-defined]
    assert refusal_record.category == "no_acting_user"  # type: ignore[attr-defined]
    assert refusal_record.correlation_id == CORRELATION_ID  # type: ignore[attr-defined]

    assert response_record.tool == "listProductSpecification"  # type: ignore[attr-defined]
    assert response_record.component == "product-catalog"  # type: ignore[attr-defined]
    assert response_record.category == "unavailable"  # type: ignore[attr-defined]
    assert response_record.correlation_id == CORRELATION_ID  # type: ignore[attr-defined]


def test_handler__invalid_caller_token_value_never_reaches_the_logs(
    handler_env: Any, guard: Any, guard_logs: _LogCapture
) -> None:
    invalid_token = "invalid-token-sentinel-value"
    event = _tools_call_event(
        tool="listProductSpecification",
        headers=_valid_headers(invalid_token),
    )
    output = lambda_handler(event, None)
    assert output == _refusal_output(7)
    assert len(guard_logs.records) == 1
    assert invalid_token not in str(guard_logs.records[0].__dict__)
    assert guard_logs.records[0].category == "no_acting_user"  # type: ignore[attr-defined]


def test_handler__malformed_correlation_is_not_logged_raw(
    handler_env: Any, guard: Any, guard_logs: _LogCapture
) -> None:
    token = _user_token(guard)
    malformed_correlation = "corr with injected text!"
    event = _tools_call_event(
        tool="listProductSpecification",
        headers={
            CALLER_TOKEN_HEADER: token,
            CORRELATION_ID_HEADER: malformed_correlation,
        },
    )
    output = lambda_handler(event, None)
    assert output == _invalid_request_output(7)
    assert len(guard_logs.records) == 1
    assert malformed_correlation not in str(guard_logs.records[0].__dict__)
    assert guard_logs.records[0].category == "invalid_request"  # type: ignore[attr-defined]
    assert guard_logs.records[0].correlation_id is None  # type: ignore[attr-defined]


def test_handler__missing_guard_configuration_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in (
        "GALAXY_AUTH_ISSUER",
        "GALAXY_AUTH_JWKS_URL",
        "GALAXY_AUTH_AUDIENCE",
        GUARD_TOOL_COMPONENT_MAP_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    event = _tools_call_event(tool="listProductSpecification", headers={})
    with pytest.raises(ValueError) as exc_info:
        lambda_handler(event, None)
    assert "GALAXY_AUTH_ISSUER" in str(exc_info.value)
