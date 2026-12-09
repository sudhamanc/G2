"""Unit tests for galaxy_common.tmf (tasks 3.1, 3.2)."""

from __future__ import annotations

import psycopg
import psycopg.errors
import pydantic
import pytest
from botocore.exceptions import ClientError

from galaxy_common.db import OccExhaustedError
from galaxy_common.tmf import (
    TmfApiError,
    TmfError,
    TmfErrorKind,
    TmfPolymorphicResource,
    TmfResource,
    map_exception,
    tmf_error_response,
)

# --------------------------------------------------------------------------
# 3.1 — resource models
# --------------------------------------------------------------------------


def test_resource_identity_fields() -> None:
    """Serialized JSON carries non-empty id, href and @type."""
    resource = TmfResource(
        id="po-1", href="https://x/productOrder/po-1", type="ProductOrder"
    )
    dumped = resource.to_tmf_dict()

    assert dumped["id"] == "po-1"
    assert dumped["href"] == "https://x/productOrder/po-1"
    assert dumped["@type"] == "ProductOrder"
    # Optional fields are omitted when None (exclude_none).
    assert "@baseType" not in dumped
    assert "@schemaLocation" not in dumped

    # Empty identity values fail validation at construction.
    with pytest.raises(pydantic.ValidationError):
        TmfResource(id="", href="https://x", type="ProductOrder")
    with pytest.raises(pydantic.ValidationError):
        TmfResource(id="po-1", href="", type="ProductOrder")
    with pytest.raises(pydantic.ValidationError):
        TmfResource(id="po-1", href="https://x", type="")


def test_resource_populate_by_name_and_alias() -> None:
    """Both the python name and the @-alias populate; serialization uses @-alias."""
    by_alias = TmfResource.model_validate(
        {"id": "1", "href": "/1", "@type": "Foo", "@baseType": "Base"}
    )
    by_name = TmfResource(id="1", href="/1", type="Foo", base_type="Base")
    assert by_alias.to_tmf_dict() == by_name.to_tmf_dict()
    assert by_name.to_tmf_dict()["@baseType"] == "Base"


def test_polymorphic_base_type_fields() -> None:
    """Polymorphic resources require non-empty @baseType and @schemaLocation."""
    resource = TmfPolymorphicResource(
        id="svc-1",
        href="https://x/service/svc-1",
        type="ConnectivityService",
        base_type="Service",
        schema_location="https://spec.example.com/service",
    )
    dumped = resource.to_tmf_dict()
    assert dumped["@baseType"] == "Service"
    assert dumped["@schemaLocation"] == "https://spec.example.com/service"

    # Missing base-type fields fail validation.
    with pytest.raises(pydantic.ValidationError):
        TmfPolymorphicResource(id="svc-1", href="/1", type="ConnectivityService")
    with pytest.raises(pydantic.ValidationError):
        TmfPolymorphicResource(
            id="svc-1",
            href="/1",
            type="ConnectivityService",
            base_type="",
            schema_location="x",
        )


# --------------------------------------------------------------------------
# 3.2 — error model and status mapping
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "expected_status"),
    [
        (TmfErrorKind.VALIDATION, 400),
        (TmfErrorKind.AUTHENTICATION, 401),
        (TmfErrorKind.AUTHORIZATION, 403),
        (TmfErrorKind.NOT_FOUND, 404),
        (TmfErrorKind.STATE_CONFLICT, 409),
        (TmfErrorKind.DOWNSTREAM_UNAVAILABLE, 503),
    ],
)
def test_status_mapping(kind: TmfErrorKind, expected_status: int) -> None:
    """Each kind maps to its fixed status with non-empty code and reason."""
    status, body = tmf_error_response(TmfApiError(kind))

    assert status == expected_status
    assert body["code"]
    assert body["reason"]
    assert body["status"] == str(expected_status)


def test_tmf_error_requires_code_and_reason() -> None:
    """TmfError cannot be built with empty code/reason (no exception-text field)."""
    with pytest.raises(pydantic.ValidationError):
        TmfError(code="", reason="x")
    with pytest.raises(pydantic.ValidationError):
        TmfError(code="400", reason="")
    # No field exists that could carry a stack trace.
    assert set(TmfError.model_fields) == {
        "code",
        "reason",
        "message",
        "status",
        "referenceError",
        "type",
    }


def test_tmf_api_error_defaults_and_override() -> None:
    """code defaults to the status string; reason to the standard reason."""
    err = TmfApiError(TmfErrorKind.VALIDATION)
    assert err.code == "400"
    assert err.reason == "InvalidInput"

    overridden = TmfApiError(TmfErrorKind.VALIDATION, reason="MissingIdempotencyKey")
    assert overridden.reason == "MissingIdempotencyKey"
    status, body = tmf_error_response(overridden)
    assert status == 400
    assert body["reason"] == "MissingIdempotencyKey"


def test_map_exception_occ_exhausted_maps_to_503() -> None:
    mapped = map_exception(OccExhaustedError(attempts=5))
    assert mapped is not None
    assert mapped.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    status, body = tmf_error_response(mapped)
    assert status == 503
    assert body["code"] and body["reason"]


def test_map_exception_unique_violation_maps_to_409_already_processed() -> None:
    mapped = map_exception(psycopg.errors.UniqueViolation("duplicate key"))
    assert mapped is not None
    assert mapped.kind is TmfErrorKind.STATE_CONFLICT
    assert mapped.reason == "AlreadyProcessed"
    status, _ = tmf_error_response(mapped)
    assert status == 409


def test_map_exception_validation_error_maps_to_400() -> None:
    with pytest.raises(pydantic.ValidationError) as exc_info:
        TmfResource(id="", href="/1", type="Foo")
    mapped = map_exception(exc_info.value)
    assert mapped is not None
    assert mapped.kind is TmfErrorKind.VALIDATION


def test_map_exception_operational_error_maps_to_503() -> None:
    mapped = map_exception(psycopg.OperationalError("connection lost"))
    assert mapped is not None
    assert mapped.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE


def test_map_exception_boto3_throttling_maps_to_503() -> None:
    error = ClientError(
        {"Error": {"Code": "ThrottlingException", "Message": "slow down"}}, "Op"
    )
    mapped = map_exception(error)
    assert mapped is not None
    assert mapped.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE


def test_map_exception_unmapped_stays_unmapped() -> None:
    """Anything else is not mapped — the factory contains it as a 500."""
    assert map_exception(ValueError("boom")) is None
    assert map_exception(RuntimeError("nope")) is None
    # A boto3 error that is not timeout/throttling stays unmapped.
    error = ClientError(
        {"Error": {"Code": "ValidationException", "Message": "bad"}}, "Op"
    )
    assert map_exception(error) is None


def test_extra_members_are_merged_but_never_override_standard_ones() -> None:
    from galaxy_common.tmf import TmfApiError, TmfErrorKind, tmf_error_response

    exc = TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="InvalidPattern",
        message="bad",
        extra={
            "@type": "PatternValidationError",
            "errors": [{"code": "X"}],
            "reason": "Hijack",
        },
    )
    status, body = tmf_error_response(exc)
    assert status == 400 and body["reason"] == "InvalidPattern"  # standard members win
    assert body["@type"] == "PatternValidationError" and body["errors"] == [
        {"code": "X"}
    ]
    _, plain = tmf_error_response(TmfApiError(TmfErrorKind.NOT_FOUND))
    assert "errors" not in plain
