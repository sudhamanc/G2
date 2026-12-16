"""Task 4.2 — closed boundary models and the error shapes (design §1/§17)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from fulfillment_core.errors import (
    VENDOR_ERROR_STATUS,
    VendorApiError,
    vendor_error_response,
)
from fulfillment_core.models import (
    SimulatorConfigUpdateModel,
    WorkCancellationRequest,
    WorkRequest,
    WorkResource,
)


def test_vendor_error_catalogue() -> None:
    assert VENDOR_ERROR_STATUS == {
        "INVALID_REQUEST": 400,
        "UNAUTHORIZED": 401,
        "NOT_FOUND": 404,
        "STATE_CONFLICT": 409,
        "TEMPORARILY_UNAVAILABLE": 503,
    }
    # FULFILLMENT_FAILED / PROVISIONING_FAILED are NOT API responses — they
    # ride the work resource (design §17).
    assert "FULFILLMENT_FAILED" not in VENDOR_ERROR_STATUS
    assert "PROVISIONING_FAILED" not in VENDOR_ERROR_STATUS


def test_vendor_error_shape() -> None:
    status, body = vendor_error_response(
        VendorApiError.invalid_request("siteRef is required")
    )
    assert status == 400
    assert body == {
        "error": {"code": "INVALID_REQUEST", "reason": "siteRef is required"}
    }


def test_vendor_error_rejects_unknown_codes() -> None:
    with pytest.raises(ValueError):
        VendorApiError("FULFILLMENT_FAILED", "not an API response")


def test_work_request_closed() -> None:
    with pytest.raises(ValidationError):
        WorkRequest.model_validate(
            {"workType": "x", "orderItemRef": "oi", "siteRef": "s", "bogus": 1}
        )


def test_work_request_missing_required_names_the_field() -> None:
    with pytest.raises(ValidationError) as excinfo:
        WorkRequest.model_validate({"workType": "x", "orderItemRef": "oi"})
    errors = excinfo.value.errors()
    assert errors[0]["type"] == "missing"
    assert errors[0]["loc"][-1] == "siteRef"


def test_cancellation_request_closed() -> None:
    with pytest.raises(ValidationError):
        WorkCancellationRequest.model_validate({"workOrderId": "wo-1", "bogus": 1})


def test_config_update_closed() -> None:
    # The read-only counters are absent from the update schema — sending
    # them is an unknown key (the closed body → 400).
    with pytest.raises(ValidationError):
        SimulatorConfigUpdateModel.model_validate({"workCounter": 3})


def test_work_resource_shape() -> None:
    resource = WorkResource.model_validate(
        {
            "workOrderId": "wo-3f2a1b9c4d5e",
            "status": "completed",
            "workType": "ott-security-activation",
            "orderItemRef": "oi-1",
            "siteRef": "site-a",
            "relatedWorkRef": None,
            "parameters": {"package": "security-pro"},
            "correlationId": "corr-3",
            "error": None,
            "createdAt": "2026-12-14T10:00:00Z",
            "updatedAt": "2026-12-14T10:00:14Z",
        }
    )
    assert resource.status == "completed"
    with pytest.raises(ValidationError):
        WorkResource.model_validate(
            {
                "workOrderId": "wo-1",
                "status": "completed",
                "workType": "x",
                "orderItemRef": "oi",
                "siteRef": "s",
                "createdAt": "2026-12-14T10:00:00Z",
                "updatedAt": "2026-12-14T10:00:14Z",
                "bogus": 1,
            }
        )
