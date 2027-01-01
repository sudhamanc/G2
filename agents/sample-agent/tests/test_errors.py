"""Unit tests for ``runtime/errors.py`` (task 3.3).

Pins design › Runtime HTTP contract (request and response envelopes, the
correlation-id pattern and fresh UUIDv4 fallback), › Error model (the exact
configuration-error codes, refusal reasons, tool-error vocabulary and error
bodies); threat-model T-2 / D-7 / I-7.
"""

from __future__ import annotations

import importlib
import re
import uuid
from types import ModuleType
from typing import Any

import pytest
from pydantic import ValidationError

UUID4_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)

EXPECTED_CONFIGURATION_ERROR_CODES = frozenset(
    {
        "AgentNotBound",
        "ProfileNotFound",
        "ProfileDeactivated",
        "SecretReferenceMissing",
        "SecretStoreUnavailable",
        "RegistryUnavailable",
        "RegistryUnauthorized",
        "FallbackProfileUnresolvable",
        "ModelProviderConfigError",
        "ModelProviderUnavailable",
        "AuthConfigurationInvalid",
        "GatewayUnauthorized",
        "GatewayUnavailable",
        "InternalError",
    }
)

EXPECTED_REFUSAL_REASONS = frozenset(
    {
        "permission_denied",
        "permission_unavailable",
        "confirmation_missing",
        "no_acting_user",
        "component_error",
    }
)


def _errors() -> ModuleType:
    return importlib.import_module("galaxy_sample_agent.runtime.errors")


def _ok_envelope() -> dict[str, Any]:
    return {
        "agent": "sample-agent",
        "sessionId": "sess-1",
        "correlationId": "corr-123",
        "status": "ok",
        "profile": "fast",
        "answer": "The active product specifications are ps-2.",
        "confirmation": None,
        "refusal": None,
    }


def _confirmation_block() -> dict[str, Any]:
    return {
        "id": "c-1",
        "tool": "updateProductSpecification",
        "arguments": {"id": "ps-1", "lifecycleStatus": "active"},
        "expiresAt": "2027-01-01T12:10:00Z",
    }


# --- request envelope ------------------------------------------------------


def test_errors__request_envelope__rejects_unknown_top_level_keys() -> None:
    errors = _errors()
    with pytest.raises(ValidationError):
        errors.RequestEnvelope.model_validate(
            {"message": "hello", "sessionId": "sess-1", "unexpected": True}
        )


def test_errors__request_envelope__rejects_unknown_confirm_keys() -> None:
    errors = _errors()
    with pytest.raises(ValidationError):
        errors.RequestEnvelope.model_validate(
            {
                "message": "hello",
                "confirm": {"id": "c-1", "approve": True, "extra": 1},
            }
        )


def test_errors__request_envelope__defaults_confirm_and_session_to_none() -> None:
    errors = _errors()
    envelope = errors.RequestEnvelope.model_validate({"message": "hello"})
    assert envelope.message == "hello"
    assert envelope.sessionId is None
    assert envelope.confirm is None


def test_errors__request_envelope__accepts_a_confirmation_choice() -> None:
    errors = _errors()
    envelope = errors.RequestEnvelope.model_validate(
        {
            "message": "hello",
            "sessionId": "sess-1",
            "confirm": {"id": "c-1", "approve": True},
        }
    )
    assert envelope.sessionId == "sess-1"
    assert envelope.confirm is not None
    assert envelope.confirm.id == "c-1"
    assert envelope.confirm.approve is True
    assert envelope.confirm == errors.ConfirmChoice(id="c-1", approve=True)


def test_errors__request_envelope__approve_must_be_a_real_boolean() -> None:
    errors = _errors()
    for value in ("yes", 1, "true", None):
        with pytest.raises(ValidationError):
            errors.RequestEnvelope.model_validate(
                {"message": "hello", "confirm": {"id": "c-1", "approve": value}}
            )
    with pytest.raises(ValidationError):
        errors.RequestEnvelope.model_validate(
            {"message": "hello", "confirm": {"id": "", "approve": True}}
        )


def test_errors__request_envelope__rejects_empty_and_blank_message() -> None:
    errors = _errors()
    for message in ("", "   ", "\n\t"):
        with pytest.raises(ValidationError):
            errors.RequestEnvelope.model_validate({"message": message})
    with pytest.raises(ValidationError):
        errors.RequestEnvelope.model_validate({"sessionId": "sess-1"})


def test_errors__request_envelope__accepts_an_8000_character_message() -> None:
    errors = _errors()
    envelope = errors.RequestEnvelope.model_validate({"message": "a" * 8000})
    assert len(envelope.message) == 8000


def test_errors__request_envelope__rejects_an_8001_character_message() -> None:
    errors = _errors()
    assert errors.MAX_MESSAGE_CHARS == 8000
    with pytest.raises(ValidationError):
        errors.RequestEnvelope.model_validate({"message": "a" * 8001})


def test_errors__request_envelope__rejects_an_empty_session_id() -> None:
    errors = _errors()
    with pytest.raises(ValidationError):
        errors.RequestEnvelope.model_validate({"message": "hello", "sessionId": ""})


# --- response envelope -----------------------------------------------------


def test_errors__response_envelope__ok_serialises_null_blocks() -> None:
    errors = _errors()
    envelope = errors.ResponseEnvelope.model_validate(_ok_envelope())
    body = envelope.to_body()
    assert body == _ok_envelope()
    assert body["confirmation"] is None
    assert body["refusal"] is None
    assert set(body) == {
        "agent",
        "sessionId",
        "correlationId",
        "status",
        "profile",
        "answer",
        "confirmation",
        "refusal",
    }


def test_errors__response_envelope__accepts_every_design_status() -> None:
    errors = _errors()
    assert errors.ResponseEnvelope.model_validate(_ok_envelope()).status == "ok"

    confirmation_required = errors.ResponseEnvelope.model_validate(
        {
            **_ok_envelope(),
            "status": "confirmation_required",
            "answer": None,
            "confirmation": _confirmation_block(),
        }
    )
    assert confirmation_required.confirmation is not None
    assert confirmation_required.confirmation.tool == "updateProductSpecification"
    assert confirmation_required.confirmation.arguments == {
        "id": "ps-1",
        "lifecycleStatus": "active",
    }
    assert confirmation_required.refusal is None

    refused = errors.ResponseEnvelope.model_validate(
        {
            **_ok_envelope(),
            "status": "refused",
            "answer": None,
            "refusal": {
                "tool": "updateProductSpecification",
                "reason": "permission_denied",
            },
        }
    )
    assert refused.refusal is not None
    assert refused.refusal.reason == "permission_denied"
    assert refused.confirmation is None

    configuration_error = errors.ResponseEnvelope.model_validate(
        {
            **_ok_envelope(),
            "status": "configuration_error",
            "profile": None,
            "answer": None,
        }
    )
    assert configuration_error.status == "configuration_error"
    assert configuration_error.profile is None


def test_errors__response_envelope__rejects_an_unknown_status() -> None:
    errors = _errors()
    with pytest.raises(ValidationError):
        errors.ResponseEnvelope.model_validate({**_ok_envelope(), "status": "failed"})


def test_errors__response_envelope__rejects_unknown_keys() -> None:
    errors = _errors()
    with pytest.raises(ValidationError):
        errors.ResponseEnvelope.model_validate({**_ok_envelope(), "extra": 1})


def test_errors__response_envelope__rejects_a_confirmation_block_outside_confirmation_required() -> (
    None
):
    errors = _errors()
    with pytest.raises(ValidationError):
        errors.ResponseEnvelope.model_validate(
            {**_ok_envelope(), "confirmation": _confirmation_block()}
        )


def test_errors__response_envelope__requires_a_confirmation_block_when_required() -> (
    None
):
    errors = _errors()
    with pytest.raises(ValidationError):
        errors.ResponseEnvelope.model_validate(
            {**_ok_envelope(), "status": "confirmation_required"}
        )


def test_errors__response_envelope__requires_a_refusal_block_when_refused() -> None:
    errors = _errors()
    with pytest.raises(ValidationError):
        errors.ResponseEnvelope.model_validate({**_ok_envelope(), "status": "refused"})


def test_errors__response_envelope__rejects_a_refusal_block_outside_refused() -> None:
    errors = _errors()
    refusal = {"tool": "updateProductSpecification", "reason": "permission_denied"}
    with pytest.raises(ValidationError):
        errors.ResponseEnvelope.model_validate({**_ok_envelope(), "refusal": refusal})
    with pytest.raises(ValidationError):
        errors.ResponseEnvelope.model_validate(
            {
                **_ok_envelope(),
                "status": "confirmation_required",
                "confirmation": _confirmation_block(),
                "refusal": refusal,
            }
        )


def test_errors__response_envelope__rejects_a_reason_outside_the_refusal_vocabulary() -> (
    None
):
    errors = _errors()
    with pytest.raises(ValidationError):
        errors.ResponseEnvelope.model_validate(
            {
                **_ok_envelope(),
                "status": "refused",
                "refusal": {
                    "tool": "updateProductSpecification",
                    "reason": "unknown_tool",
                },
            }
        )


def test_errors__response_envelope__rejects_an_invalid_correlation_id() -> None:
    errors = _errors()
    for bad in ("", "bad id", "corr\n", "x" * 129, "corr/1"):
        with pytest.raises(ValidationError):
            errors.ResponseEnvelope.model_validate(
                {**_ok_envelope(), "correlationId": bad}
            )


def test_errors__confirmation_block__rejects_unknown_keys_and_missing_fields() -> None:
    errors = _errors()
    block = errors.ConfirmationBlock.model_validate(_confirmation_block())
    assert block.model_dump(mode="json") == _confirmation_block()
    with pytest.raises(ValidationError):
        errors.ConfirmationBlock.model_validate({**_confirmation_block(), "extra": "x"})
    with pytest.raises(ValidationError):
        errors.ConfirmationBlock.model_validate(
            {"id": "c-1", "tool": "updateProductSpecification", "arguments": {}}
        )


# --- vocabulary ------------------------------------------------------------


def test_errors__configuration_error_codes_are_exact() -> None:
    errors = _errors()
    assert errors.CONFIGURATION_ERROR_CODES == EXPECTED_CONFIGURATION_ERROR_CODES
    assert len(errors.CONFIGURATION_ERROR_CODES) == 14


def test_errors__configuration_error_body__validates_each_design_code() -> None:
    errors = _errors()
    for code in sorted(EXPECTED_CONFIGURATION_ERROR_CODES):
        body = errors.ConfigurationErrorBody.model_validate(
            {
                "status": "configuration_error",
                "error": {"code": code, "message": "agent sample-agent"},
            }
        )
        assert body.error.code == code
    with pytest.raises(ValidationError):
        errors.ConfigurationErrorBody.model_validate(
            {
                "status": "configuration_error",
                "error": {"code": "SomethingElse", "message": "x"},
            }
        )
    with pytest.raises(ValidationError):
        errors.ConfigurationErrorBody.model_validate(
            {
                "status": "configuration_error",
                "error": {
                    "code": "AgentNotBound",
                    "message": "x",
                    "url": "https://internal",
                },
            }
        )


def test_errors__configuration_error_body__accepts_the_app_wrapper_500_body() -> None:
    errors = _errors()
    from galaxy_sample_agent.runtime import app

    body = app.configuration_error_body(
        code="ProfileDeactivated", agent="sample-agent", profile="fast"
    )
    validated = errors.ConfigurationErrorBody.model_validate(body)
    assert validated.status == "configuration_error"
    assert validated.error.code == "ProfileDeactivated"
    assert "fast" in validated.error.message


def test_errors__refusal_reasons_are_exact_and_match_the_audit_vocabulary() -> None:
    errors = _errors()
    from galaxy_sample_agent.runtime import audit

    assert errors.REFUSAL_REASONS == EXPECTED_REFUSAL_REASONS
    assert errors.REFUSAL_REASONS == audit.REFUSAL_REASONS


def test_errors__tool_error_categories_match_the_gateway_client_vocabulary() -> None:
    errors = _errors()
    from galaxy_sample_agent.runtime import gateway_client

    assert errors.TOOL_ERROR_CATEGORIES == gateway_client.TOOL_ERROR_CATEGORIES


def test_errors__tool_error_envelope__validates_component_category_shape() -> None:
    errors = _errors()
    envelope = errors.ToolErrorEnvelope.model_validate(
        {
            "message": "product-catalog: unavailable",
            "data": {"component": "product-catalog", "category": "unavailable"},
        }
    )
    assert envelope.data.component == "product-catalog"
    assert envelope.data.category == "unavailable"

    with pytest.raises(ValidationError):
        errors.ToolErrorEnvelope.model_validate(
            {
                "message": "product-catalog: boom",
                "data": {"component": "product-catalog", "category": "unavailable"},
            }
        )
    with pytest.raises(ValidationError):
        errors.ToolErrorEnvelope.model_validate(
            {
                "message": "product-catalog: not_a_category",
                "data": {"component": "product-catalog", "category": "not_a_category"},
            }
        )
    with pytest.raises(ValidationError):
        errors.ToolErrorEnvelope.model_validate(
            {
                "message": "product-catalog: validation_error",
                "data": {
                    "component": "product-catalog",
                    "category": "validation_error",
                    "reason": "x" * 301,
                },
            }
        )
    with pytest.raises(ValidationError):
        errors.ToolErrorEnvelope.model_validate(
            {
                "message": "product-catalog: unavailable",
                "data": {
                    "component": "product-catalog",
                    "category": "unavailable",
                    "extra": True,
                },
            }
        )


# --- correlation id --------------------------------------------------------


def test_errors__correlation_id__validates_the_design_pattern() -> None:
    errors = _errors()
    assert errors.CORRELATION_ID_PATTERN == r"^[A-Za-z0-9._:-]{1,128}$"
    for good in ("corr-123", "A.B:C_D-9", "a" * 128, str(uuid.uuid4())):
        assert errors.validate_correlation_id(good) == good
    assert errors.validate_correlation_id("a" * 129) is None
    for bad in ("", "has space", "corr/1", "corr\n", "corr=1", None):
        assert errors.validate_correlation_id(bad) is None


def test_errors__correlation_id__absent_or_malformed_generates_a_fresh_uuid4() -> None:
    errors = _errors()
    first = errors.resolve_correlation_id(None)
    second = errors.resolve_correlation_id(None)
    assert UUID4_RE.match(first) and UUID4_RE.match(second)
    assert first != second

    malformed = errors.resolve_correlation_id("bad id")
    assert UUID4_RE.match(malformed)
    assert malformed != "bad id"
    assert UUID4_RE.match(errors.resolve_correlation_id(""))

    # A valid header value is echoed unchanged.
    assert errors.resolve_correlation_id("corr-123") == "corr-123"
    assert errors.resolve_correlation_id("a" * 128) == "a" * 128


# --- error bodies ----------------------------------------------------------


def test_errors__error_body__builds_the_unauthorized_and_invalid_request_shapes() -> (
    None
):
    errors = _errors()
    assert errors.error_body("Unauthorized") == {"error": {"code": "Unauthorized"}}
    assert errors.error_body("InvalidRequest", "request body is not valid JSON") == {
        "error": {"code": "InvalidRequest", "message": "request body is not valid JSON"}
    }
    response = errors.ErrorResponse.model_validate({"error": {"code": "Unauthorized"}})
    assert response.error.message is None


def test_errors__error_response__rejects_unknown_keys() -> None:
    errors = _errors()
    with pytest.raises(ValidationError):
        errors.ErrorResponse.model_validate(
            {"error": {"code": "Unauthorized", "detail": "x"}}
        )
    with pytest.raises(ValidationError):
        errors.ErrorResponse.model_validate(
            {"error": {"code": "Unauthorized"}, "extra": True}
        )
