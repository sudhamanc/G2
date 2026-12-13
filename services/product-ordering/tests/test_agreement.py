"""Unit tests for the agreement client + verification (task 3.1).

Covers the verify line: every hub error code maps to the expected TMF
status/reason (D13), malformed payloads fail closed with 503 (T-15), and the
leak test asserts the target's response body never appears in any 400 message
(threat-model-1). Also the verification rules (active / customer-is-party)
and the id-only read (the ``href`` is never fetched — build-verification
point 1).
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from product_ordering import agreement


class FakeTransport:
    """Scripted hub-seam transport: records the request, returns the script."""

    def __init__(
        self,
        status: int = 200,
        body: dict[str, Any] | None = None,
        raises: Exception | None = None,
    ) -> None:
        self.status = status
        self.body = body
        self.raises = raises
        self.calls: list[dict[str, Any]] = []

    def request(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        body: str | None,
        timeout_s: float,
    ) -> tuple[int, str]:
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": headers,
                "body": body,
                "timeout_s": timeout_s,
            }
        )
        if self.raises is not None:
            raise self.raises
        return self.status, json.dumps(self.body) if self.body is not None else ""


def _agreement_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": "agr-1",
        "@type": "Agreement",
        "name": "Enterprise agreement",
        "status": "active",
        "agreementPeriod": {
            "startDateTime": "2026-01-01T00:00:00Z",
            "endDateTime": "2027-06-30T00:00:00Z",
        },
        "engagedParty": [{"id": "cust-1", "@type": "RelatedParty"}],
        "agreementItem": [
            {
                "id": "ai-1",
                "productSpecification": {"id": "ps-1"},
                "quantity": 5,
            }
        ],
    }
    payload.update(overrides)
    return payload


def _completed(data: Any) -> dict[str, Any]:
    return {"status": "completed", "data": data}


def _failed(
    retryable: bool, code: str, message: str = "target responded 404"
) -> dict[str, Any]:
    return {
        "status": "failed",
        "error": {"retryable": retryable, "code": code, "message": message},
    }


def _client(transport: FakeTransport) -> agreement.AgreementClient:
    return agreement.AgreementClient(
        base_url="https://hub.example.com",
        system_id="agreement-system",
        token_provider=lambda: "m2m-token",
        transport=transport,
    )


def _read(
    client: agreement.AgreementClient, agreement_id: str = "agr-1"
) -> agreement.Agreement:
    return client.read(
        agreement_id=agreement_id,
        idempotency_key="agreement-read:key-1",
        correlation_id="corr-1",
    )


# ==========================================================================
# The call shape (D5)
# ==========================================================================


def test_read_posts_the_invoke_request_with_the_m2m_bearer() -> None:
    transport = FakeTransport(body=_completed(_agreement_payload()))
    client = _client(transport)
    result = _read(client)
    assert result.id == "agr-1"
    assert len(transport.calls) == 1
    call = transport.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "https://hub.example.com/invoke"
    assert call["headers"]["Authorization"] == "Bearer m2m-token"
    assert call["headers"]["X-Correlation-Id"] == "corr-1"
    body = json.loads(call["body"])
    assert body == {
        "systemId": "agreement-system",
        "operation": "getAgreement",
        "payload": {"agreementId": "agr-1"},
        "idempotencyKey": "agreement-read:key-1",
        "correlationId": "corr-1",
    }


def test_read_resolves_by_id_only_the_href_is_never_fetched() -> None:
    """Build-verification point 1 (T-4): the payload carries only the
    agreement id — no caller-supplied URL is ever fetched."""
    transport = FakeTransport(body=_completed(_agreement_payload()))
    client = _client(transport)
    _read(client)
    call = transport.calls[0]
    body = json.loads(call["body"])
    assert set(body["payload"]) == {"agreementId"}
    # Exactly one call — the /invoke seam; nothing else is fetched.
    assert len(transport.calls) == 1


def test_missing_config_fails_cleanly_with_503() -> None:
    client = agreement.AgreementClient(
        base_url="", system_id="", token_provider=None, transport=FakeTransport()
    )
    with pytest.raises(TmfApiError) as excinfo:
        _read(client)
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "AgreementSystemUnavailable"


# ==========================================================================
# D13 failure mapping — every hub error code
# ==========================================================================


@pytest.mark.parametrize(
    ("code", "expected_kind"),
    [
        # Retryable → 503.
        ("target-timeout", TmfErrorKind.DOWNSTREAM_UNAVAILABLE),
        ("target-5xx", TmfErrorKind.DOWNSTREAM_UNAVAILABLE),
        ("target-429", TmfErrorKind.DOWNSTREAM_UNAVAILABLE),
        ("connection-error", TmfErrorKind.DOWNSTREAM_UNAVAILABLE),
        ("rate-limited", TmfErrorKind.DOWNSTREAM_UNAVAILABLE),
        # Non-retryable target-4xx → 400 (the definitive verdict; covers the
        # unknown-agreement 404).
        ("target-4xx", TmfErrorKind.VALIDATION),
        # Any other non-retryable → 503 (registry/configuration fault).
        ("unknown-system", TmfErrorKind.DOWNSTREAM_UNAVAILABLE),
        ("unknown-operation", TmfErrorKind.DOWNSTREAM_UNAVAILABLE),
        ("ssrf-blocked", TmfErrorKind.DOWNSTREAM_UNAVAILABLE),
        ("mapping-error", TmfErrorKind.DOWNSTREAM_UNAVAILABLE),
        ("mapping-not-active", TmfErrorKind.DOWNSTREAM_UNAVAILABLE),
        ("missing-path-param", TmfErrorKind.DOWNSTREAM_UNAVAILABLE),
    ],
)
def test_every_hub_error_code_maps_per_d13(
    code: str, expected_kind: TmfErrorKind
) -> None:
    retryable = code in (
        "target-timeout",
        "target-5xx",
        "target-429",
        "connection-error",
        "rate-limited",
    )
    transport = FakeTransport(body=_failed(retryable, code))
    client = _client(transport)
    with pytest.raises(TmfApiError) as excinfo:
        _read(client)
    assert excinfo.value.kind is expected_kind
    if expected_kind is TmfErrorKind.VALIDATION:
        assert excinfo.value.reason == "AgreementVerificationFailed"
        assert "agr-1" in (excinfo.value.message or "")
    else:
        assert excinfo.value.reason == "AgreementSystemUnavailable"


def test_retryable_failure_without_an_error_object_is_503() -> None:
    transport = FakeTransport(body={"status": "failed"})
    with pytest.raises(TmfApiError) as excinfo:
        _read(_client(transport))
    assert excinfo.value.reason == "AgreementSystemUnavailable"


def test_hub_http_5xx_is_503() -> None:
    transport = FakeTransport(status=503, body={"reason": "ServiceUnavailable"})
    with pytest.raises(TmfApiError) as excinfo:
        _read(_client(transport))
    assert excinfo.value.reason == "AgreementSystemUnavailable"


def test_transport_exception_is_503_without_detail() -> None:
    transport = FakeTransport(raises=TimeoutError("connect to hub timed out"))
    with pytest.raises(TmfApiError) as excinfo:
        _read(_client(transport))
    assert excinfo.value.reason == "AgreementSystemUnavailable"
    assert "connect to hub" not in (excinfo.value.message or "")


def test_unexpected_result_status_is_503() -> None:
    transport = FakeTransport(body={"status": "accepted"})
    with pytest.raises(TmfApiError) as excinfo:
        _read(_client(transport))
    assert excinfo.value.reason == "AgreementSystemUnavailable"


# ==========================================================================
# Malformed payloads fail closed (T-15)
# ==========================================================================


@pytest.mark.parametrize(
    "missing", ["id", "status", "engagedParty", "agreementPeriod", "agreementItem"]
)
def test_malformed_agreement_payload_is_503(missing: str) -> None:
    payload = _agreement_payload()
    del payload[missing]
    transport = FakeTransport(body=_completed(payload))
    with pytest.raises(TmfApiError) as excinfo:
        _read(_client(transport))
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "AgreementSystemUnavailable"


def test_completed_without_data_is_503() -> None:
    transport = FakeTransport(body={"status": "completed"})
    with pytest.raises(TmfApiError) as excinfo:
        _read(_client(transport))
    assert excinfo.value.reason == "AgreementSystemUnavailable"


def test_a_different_agreement_id_is_503() -> None:
    transport = FakeTransport(body=_completed(_agreement_payload(id="agr-999")))
    with pytest.raises(TmfApiError) as excinfo:
        _read(_client(transport))
    assert excinfo.value.reason == "AgreementSystemUnavailable"


# ==========================================================================
# Error hygiene (threat-model-1): the target's body never leaks
# ==========================================================================


def test_400_message_never_carries_the_target_response_body() -> None:
    """The leak test: a target 4xx whose body carries sensitive detail — the
    400 names only the agreement + the fact of rejection."""
    secret_marker = "INTERNAL-TARGET-BODY-DETAIL-9f3a"
    transport = FakeTransport(
        body=_failed(
            False,
            "target-4xx",
            message=f"target responded 404: {secret_marker}",
        )
    )
    with pytest.raises(TmfApiError) as excinfo:
        _read(_client(transport))
    error = excinfo.value
    assert error.kind is TmfErrorKind.VALIDATION
    assert error.reason == "AgreementVerificationFailed"
    assert secret_marker not in (error.message or "")
    assert "target responded" not in (error.message or "")
    assert "agr-1" in (error.message or "")


def test_503_messages_never_carry_internal_detail() -> None:
    transport = FakeTransport(
        body=_failed(True, "target-5xx", message="INTERNAL-DETAIL-77")
    )
    with pytest.raises(TmfApiError) as excinfo:
        _read(_client(transport))
    assert "INTERNAL-DETAIL-77" not in (excinfo.value.message or "")


# ==========================================================================
# Verification (active / customer-is-party)
# ==========================================================================


def _order(customer: str | None = "cust-1") -> dict[str, Any]:
    order: dict[str, Any] = {"productOrderItem": []}
    if customer is not None:
        order["relatedParty"] = [
            {"role": "customer", "partyOrPartyRole": {"id": customer}}
        ]
    return order


def test_verify_accepts_an_active_agreement_naming_the_customer() -> None:
    client = _client(FakeTransport(body=_completed(_agreement_payload())))
    agreement_model = _read(client)
    agreement.verify_agreement(agreement=agreement_model, order=_order("cust-1"))


def test_verify_rejects_a_non_active_agreement_naming_the_state() -> None:
    client = _client(
        FakeTransport(body=_completed(_agreement_payload(status="suspended")))
    )
    agreement_model = _read(client)
    with pytest.raises(TmfApiError) as excinfo:
        agreement.verify_agreement(agreement=agreement_model, order=_order())
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert excinfo.value.reason == "AgreementVerificationFailed"
    assert "agr-1" in (excinfo.value.message or "")
    assert "suspended" in (excinfo.value.message or "")


def test_verify_rejects_a_customer_that_is_not_a_party() -> None:
    client = _client(FakeTransport(body=_completed(_agreement_payload())))
    agreement_model = _read(client)
    with pytest.raises(TmfApiError) as excinfo:
        agreement.verify_agreement(agreement=agreement_model, order=_order("cust-2"))
    assert excinfo.value.reason == "AgreementVerificationFailed"
    assert "cust-2" in (excinfo.value.message or "")


def test_verify_rejects_an_order_with_no_customer_party() -> None:
    client = _client(FakeTransport(body=_completed(_agreement_payload())))
    agreement_model = _read(client)
    with pytest.raises(TmfApiError) as excinfo:
        agreement.verify_agreement(agreement=agreement_model, order=_order(None))
    assert excinfo.value.reason == "AgreementVerificationFailed"
    assert "no customer party" in (excinfo.value.message or "")


def test_verify_accepts_when_any_customer_party_is_engaged() -> None:
    payload = _agreement_payload(engagedParty=[{"id": "cust-9"}, {"id": "cust-1"}])
    client = _client(FakeTransport(body=_completed(payload)))
    agreement_model = _read(client)
    agreement.verify_agreement(agreement=agreement_model, order=_order("cust-1"))
