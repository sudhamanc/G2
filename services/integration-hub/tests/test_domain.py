"""Error-classification predicate tests (task 3.2, design §3.5/§9).

Every row of the §3.5 table plus the seam-vs-management mapping rules:
business outcomes are ``200`` envelopes on the seam, TMF ``Error`` on
management.
"""

from __future__ import annotations

import pytest

from integration_hub.domain import (
    RETRYABLE_CODES,
    ConnectorError,
    ConnectorResult,
    ErrorCode,
    classify_http_status,
    failed,
    is_retryable,
)

#: The §3.5 table: code → retryable.
TABLE: dict[str, bool] = {
    "connection-error": True,
    "target-timeout": True,
    "target-429": True,
    "target-5xx": True,
    "rate-limited": True,
    "mapping-timeout": True,
    "mapping-error": True,
    "hub-unavailable": True,
    "target-4xx": False,
    "target-redirect": False,
    "unknown-system": False,
    "unknown-operation": False,
    "ssrf-blocked": False,
    "mapping-not-active": False,
    "duplicate-external-ref": False,
}


@pytest.mark.parametrize(("code", "retryable"), sorted(TABLE.items()))
def test_every_row_of_the_classification_table(code: str, retryable: bool) -> None:
    assert is_retryable(code) is retryable
    result = failed(code, "detail")
    assert result.status == "failed"
    assert result.error is not None
    assert result.error.retryable is retryable
    assert result.error.code == code


def test_retryable_set_matches_the_table() -> None:
    assert RETRYABLE_CODES == frozenset(
        code for code, retryable in TABLE.items() if retryable
    )


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (429, "target-429"),
        (500, "target-5xx"),
        (502, "target-5xx"),
        (503, "target-5xx"),
        (301, "target-redirect"),
        (302, "target-redirect"),
        (400, "target-4xx"),
        (401, "target-4xx"),
        (403, "target-4xx"),
        (409, "target-4xx"),  # a target's TMF 409 reject is non-retryable
    ],
)
def test_http_status_classification(status: int, code: str) -> None:
    result = classify_http_status(status)
    assert result.status == "failed"
    assert result.error is not None
    assert result.error.code == code


def test_2xx_is_not_classified_here() -> None:
    with pytest.raises(ValueError):
        classify_http_status(200)


def test_envelope_serialization() -> None:
    """The seam wire shape: camelCase ``externalRef``, nested ``error``."""
    result = ConnectorResult(status="accepted", external_ref="act-456", data={"a": 1})
    assert result.to_envelope() == {
        "status": "accepted",
        "externalRef": "act-456",
        "data": {"a": 1},
    }
    failure = failed(ErrorCode.TARGET_TIMEOUT, "target read timeout")
    assert failure.to_envelope() == {
        "status": "failed",
        "error": {
            "retryable": True,
            "code": "target-timeout",
            "message": "target read timeout",
        },
    }


def test_connector_error_model_requires_code_and_message() -> None:
    with pytest.raises(ValueError):
        ConnectorError(retryable=True, code="", message="x")
    with pytest.raises(ValueError):
        ConnectorError(retryable=True, code="x", message="")
