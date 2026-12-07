"""Unit tests for the hub-boundary publish path (tasks 3.1 + 3.2).

Covers the task verify clauses: each missing/inconsistent field is named in
the 400 (rules 1–5), the size-bound rejections (rule 0, TM-05), the secrets-
guard rejection with no value echo (rule 6, TM-03), the PutEvents error
mapping (parameter rejections → 400, throttle → 503), and the D10
caller↔component binding (an unbound client gets 403 with no PutEvents call;
a bound client proceeds).
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from botocore.exceptions import ClientError
from conftest import FakeEventBridge, FakePolicyClient
from galaxy_common.auth import use_caller
from galaxy_common.handler import TmfRequest, parse_request
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind, map_exception
from event_hub_principals import M2M_DEMO

from event_hub import deps, publish
from event_hub.publish import (
    extract_source_component,
    publish_business,
    publish_envelope,
    validate_envelope,
)

ORDER_EVENT_ID = "3f7a9c2e-1b4d-4e8a-9c2f-5d6e7f8a9b0c"


def _envelope(**overrides: Any) -> dict[str, Any]:
    """The contract's order-scoped example envelope (valid by default)."""
    envelope: dict[str, Any] = {
        "specversion": "1.0",
        "id": ORDER_EVENT_ID,
        "source": "urn:galaxy:product-ordering",
        "type": "galaxy.product-ordering.ProductOrderStateChangeEvent",
        "subject": "po-1",
        "datacontenttype": "application/json",
        "correlationid": "corr-abc-123",
        "orderid": "po-1",
        "data": {
            "eventId": ORDER_EVENT_ID,
            "eventTime": "2026-12-04T10:00:00Z",
            "eventType": "ProductOrderStateChangeEvent",
            "correlationId": "corr-abc-123",
            "event": {"productOrder": {"id": "po-1", "state": "inProgress"}},
        },
    }
    envelope.update(overrides)
    return envelope


def _non_order_envelope() -> dict[str, Any]:
    """The contract's non-order example: correlationid present, no orderid.

    The event name ``ProductSpecificationLifecycleChangeEvent`` is exactly 40
    characters — the board ruling m-0030/m-0031 exempts controlled catalog
    identifiers (type/source/subject/eventType) from the bare-40-char token
    pattern only, so this legitimate name passes while a real 40-char secret
    in the payload is still rejected (see the regression tests below).
    """
    event_id = "8b1c2d3e-4f5a-4b6c-7d8e-9f0a1b2c3d4e"
    return {
        "specversion": "1.0",
        "id": event_id,
        "source": "urn:galaxy:product-catalog",
        "type": "galaxy.product-catalog.ProductSpecificationLifecycleChangeEvent",
        "subject": "ps-42",
        "datacontenttype": "application/json",
        "correlationid": "corr-xyz-789",
        "data": {
            "eventId": event_id,
            "eventTime": "2026-12-04T10:05:00Z",
            "eventType": "ProductSpecificationLifecycleChangeEvent",
            "correlationId": "corr-xyz-789",
            "event": {
                "productSpecification": {"id": "ps-42", "lifecycleStatus": "active"}
            },
        },
    }


def _request(body: Any, *, raw_body: str | None = None) -> TmfRequest:
    event = make_api_event(method="POST", path="/tmf-api/event/v4/publish", body=body)
    request = parse_request(event)
    if raw_body is not None:
        # Re-parse with an explicit raw body (the size-bound tests need a
        # body whose serialized length differs from the parsed object's).
        request = parse_request({**event, "body": raw_body})
    return request


def _invalid_envelope(envelope: dict[str, Any]) -> TmfApiError:
    with pytest.raises(TmfApiError) as excinfo:
        validate_envelope(envelope)
    error = excinfo.value
    assert error.kind is TmfErrorKind.VALIDATION
    assert error.reason == "InvalidEnvelope"
    assert error.code == "400"
    assert error.message
    return error


# --------------------------------------------------------------------------
# Rule 1–2: CloudEvents shape — each missing/inconsistent field is named
# --------------------------------------------------------------------------


def test_valid_envelope_passes() -> None:
    validate_envelope(_envelope())
    validate_envelope(_non_order_envelope())


def test_missing_specversion_is_named() -> None:
    envelope = _envelope()
    del envelope["specversion"]
    assert "specversion" in _invalid_envelope(envelope).message


def test_non_uuid_id_is_named() -> None:
    assert "id" in _invalid_envelope(_envelope(id="not-a-uuid")).message


def test_bad_source_pattern_is_named() -> None:
    assert (
        "source"
        in _invalid_envelope(_envelope(source="urn:other:product-ordering")).message
    )


def test_bad_type_pattern_is_named() -> None:
    error = _invalid_envelope(_envelope(type="not-a-galaxy-type"))
    assert "type" in (error.message or "")
    assert (
        error.message
        == "invalid field: type (expected galaxy.<component>.<TmfEventType>)"
    )


def test_missing_subject_is_named() -> None:
    envelope = _envelope()
    del envelope["subject"]
    assert "subject" in _invalid_envelope(envelope).message


def test_bad_datacontenttype_is_named() -> None:
    assert (
        "datacontenttype"
        in _invalid_envelope(_envelope(datacontenttype="text/plain")).message
    )


def test_missing_data_is_named() -> None:
    envelope = _envelope()
    del envelope["data"]
    assert "data" in _invalid_envelope(envelope).message


def test_missing_data_event_id_is_named() -> None:
    envelope = _envelope()
    del envelope["data"]["eventId"]
    assert "data.eventId" in _invalid_envelope(envelope).message


def test_bad_data_event_time_is_named() -> None:
    envelope = _envelope()
    envelope["data"]["eventTime"] = "not-a-date"
    assert "data.eventTime" in _invalid_envelope(envelope).message


def test_missing_data_event_object_is_named() -> None:
    envelope = _envelope()
    envelope["data"]["event"] = "not-an-object"
    assert "data.event" in _invalid_envelope(envelope).message


# --------------------------------------------------------------------------
# Rule 3–4: extensions — correlationid always, orderid only on order-scoped
# --------------------------------------------------------------------------


def test_missing_correlationid_is_named() -> None:
    envelope = _envelope()
    del envelope["correlationid"]
    error = _invalid_envelope(envelope)
    assert error.message == "missing required extension: correlationid"


def test_missing_orderid_on_order_scoped_event_is_named() -> None:
    envelope = _envelope()
    del envelope["orderid"]
    error = _invalid_envelope(envelope)
    assert error.message == "missing required extension: orderid (order-scoped event)"


def test_non_order_event_without_orderid_is_accepted() -> None:
    # The board ruling m-0025: orderid is required only on order-scoped
    # events (the type-name heuristic); a catalog change is accepted.
    validate_envelope(_non_order_envelope())


def test_order_scope_uses_the_type_name_heuristic() -> None:
    assert extract_source_component(_envelope()) == "product-ordering"
    assert extract_source_component(_non_order_envelope()) == "product-catalog"
    assert extract_source_component({"source": "nonsense"}) is None
    assert extract_source_component({}) is None


# --------------------------------------------------------------------------
# Rule 5: consistency
# --------------------------------------------------------------------------


def test_component_mismatch_is_named() -> None:
    envelope = _envelope(source="urn:galaxy:product-catalog")
    error = _invalid_envelope(envelope)
    assert "type/source" in (error.message or "")


def test_event_id_mismatch_is_named() -> None:
    envelope = _envelope()
    envelope["data"]["eventId"] = "8b1c2d3e-4f5a-4b6c-7d8e-9f0a1b2c3d4e"
    assert "data.eventId" in _invalid_envelope(envelope).message


def test_correlation_id_mismatch_is_named() -> None:
    envelope = _envelope()
    envelope["data"]["correlationId"] = "corr-other"
    assert "data.correlationId" in _invalid_envelope(envelope).message


# --------------------------------------------------------------------------
# Rule 0: size bounds (TM-05)
# --------------------------------------------------------------------------


def test_oversized_body_is_rejected() -> None:
    big = "x" * (publish.MAX_BODY_BYTES + 1)
    envelope = _envelope()
    envelope["data"]["event"] = {"blob": big}
    with pytest.raises(TmfApiError) as excinfo:
        validate_envelope(envelope, raw_body=json.dumps(envelope))
    assert excinfo.value.reason == "InvalidEnvelope"
    assert excinfo.value.message == "envelope exceeds maximum size"


def test_oversized_subject_is_rejected() -> None:
    envelope = _envelope(subject="s" * (publish.MAX_SUBJECT_LENGTH + 1))
    error = _invalid_envelope(envelope)
    assert "subject" in (error.message or "")


def test_body_at_the_bound_passes() -> None:
    envelope = _envelope()
    raw = json.dumps(envelope)
    validate_envelope(envelope, raw_body=raw)  # under the bound


# --------------------------------------------------------------------------
# Rule 6: boundary secrets guard (TM-03) — no value echo
# --------------------------------------------------------------------------


def test_secret_shaped_value_is_rejected_without_echo() -> None:
    # The guard is pattern-based (fail-closed): an AWS access-key-id shape is
    # one of the platform's secret patterns (py-common secrets.py).
    secret = "AKIAIOSFODNN7EXAMPLE"
    envelope = _envelope()
    envelope["data"]["event"] = {"credentials": {"accessKeyId": secret}}
    error = _invalid_envelope(envelope)
    assert error.message == "secret-shaped value detected in event envelope"
    assert secret not in (error.message or "")
    assert str(error)  # the exception's own string carries no value either
    assert secret not in str(error)


def test_secret_in_extension_is_rejected() -> None:
    # The guard runs on the FULL envelope — a secret smuggled into an
    # extension is caught too (the publisher-side guard covers the same).
    # Both correlationid fields carry the secret-shaped value so the
    # consistency check (rule 5) passes and rule 6 is what rejects.
    secret = "token=abcdefghij123456"
    envelope = _envelope(correlationid=secret)
    envelope["data"]["correlationId"] = secret
    error = _invalid_envelope(envelope)
    assert error.message == "secret-shaped value detected in event envelope"
    assert secret not in (error.message or "")


def test_40char_event_name_passes_but_40char_secret_in_data_is_rejected() -> None:
    # Board ruling m-0030/m-0031 regression: the contract's own non-order
    # example (a 40-char TMF event name) is a controlled identifier and
    # passes; a real 40-char base64 secret embedded in the payload is still
    # rejected — the skip applies to the identifier values ONLY.
    validate_envelope(_non_order_envelope())  # 40-char event name accepted
    secret = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"  # 40-char base64 secret
    assert len(secret) == 40
    envelope = _envelope()
    envelope["data"]["event"] = {"credentials": {"secretAccessKey": secret}}
    error = _invalid_envelope(envelope)
    assert error.message == "secret-shaped value detected in event envelope"
    assert secret not in (error.message or "")


# --------------------------------------------------------------------------
# publish_envelope: the PutEvents mapping + error mapping
# --------------------------------------------------------------------------


def test_put_events_mapping() -> None:
    events = FakeEventBridge()
    envelope = _envelope()
    publish_envelope(envelope, events=events, bus_name="galaxy-events")
    assert len(events.put_events_calls) == 1
    entry = events.put_events_calls[0][0]
    assert entry["EventBusName"] == "galaxy-events"
    assert entry["Source"] == "urn:galaxy:product-ordering"
    assert entry["DetailType"] == "galaxy.product-ordering.ProductOrderStateChangeEvent"
    # The whole envelope rides as Detail (extensions + data inside) — this is
    # what makes detail.orderid rule matching possible.
    assert json.loads(entry["Detail"]) == envelope
    assert entry["Resources"] == ["po-1"]


def test_put_events_parameter_rejection_maps_to_400() -> None:
    events = FakeEventBridge()
    events.put_events_error = ClientError(
        {"Error": {"Code": "InvalidParameterException", "Message": "bad"}}, "PutEvents"
    )
    with pytest.raises(TmfApiError) as excinfo:
        publish_envelope(_envelope(), events=events, bus_name="galaxy-events")
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert excinfo.value.reason == "InvalidEnvelope"
    assert "InvalidParameterException" in (excinfo.value.message or "")


def test_put_events_validation_exception_maps_to_400() -> None:
    events = FakeEventBridge()
    events.put_events_error = ClientError(
        {"Error": {"Code": "ValidationException", "Message": "bad"}}, "PutEvents"
    )
    with pytest.raises(TmfApiError) as excinfo:
        publish_envelope(_envelope(), events=events, bus_name="galaxy-events")
    assert excinfo.value.kind is TmfErrorKind.VALIDATION


def test_put_events_throttle_propagates_to_503_mapping() -> None:
    events = FakeEventBridge()
    events.put_events_error = ClientError(
        {"Error": {"Code": "ThrottlingException", "Message": "slow down"}}, "PutEvents"
    )
    with pytest.raises(ClientError) as excinfo:
        publish_envelope(_envelope(), events=events, bus_name="galaxy-events")
    # The delivered map_exception maps throttle/timeout codes to 503.
    mapped = map_exception(excinfo.value)
    assert mapped is not None
    assert mapped.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE


def test_failed_entry_maps_to_503() -> None:
    events = FakeEventBridge()
    events.put_events_failed_count = 1
    with pytest.raises(TmfApiError) as excinfo:
        publish_envelope(_envelope(), events=events, bus_name="galaxy-events")
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE


# --------------------------------------------------------------------------
# D10: caller↔component binding (TM-01 / T-3)
# --------------------------------------------------------------------------


def test_unbound_client_gets_403_and_no_put_events(
    vp: FakePolicyClient, dsql: Any
) -> None:
    # The Cedar policy denies any client not bound to the claimed component.
    # (The dsql fixture backs the deny audit write — policy.authorize audits
    # denials in the caller's DSQL transaction context.)
    vp.decision = "IMPLICIT_DENY"
    events = FakeEventBridge()
    deps.set_events(events)
    with use_caller(M2M_DEMO), pytest.raises(TmfApiError) as excinfo:
        publish_business(_request(_envelope()))
    assert excinfo.value.kind is TmfErrorKind.AUTHORIZATION
    assert excinfo.value.code == "403"
    # No PutEvents call — the denial happens before validation and the put.
    assert events.put_events_calls == []
    # The decision carried the claimed component into the Cedar context.
    assert len(vp.calls) == 1
    context = vp.calls[0]["context"]
    assert context["sourceComponent"] == {"string": "product-ordering"}
    assert vp.calls[0]["action"] == {
        "actionType": "GalaxyIdentity::Action",
        "actionId": "publishEvent",
    }
    assert vp.calls[0]["resource"] == {
        "entityType": "EventEnvelope",
        "entityId": "collection",
    }


def test_bound_client_proceeds(vp: FakePolicyClient) -> None:
    events = FakeEventBridge()
    deps.set_events(events)
    with use_caller(M2M_DEMO):
        response = publish_business(_request(_envelope()))
    assert response.status == 202
    assert response.body == {"eventId": ORDER_EVENT_ID, "status": "accepted"}
    assert len(events.put_events_calls) == 1
    assert len(vp.calls) == 1


def test_absent_source_fails_closed_with_403(vp: FakePolicyClient) -> None:
    # An absent/invalid source cannot match the Cedar condition → 403, and
    # no policy call that could not allow is made.
    envelope = _envelope()
    del envelope["source"]
    events = FakeEventBridge()
    deps.set_events(events)
    with use_caller(M2M_DEMO), pytest.raises(TmfApiError) as excinfo:
        publish_business(_request(envelope))
    assert excinfo.value.kind is TmfErrorKind.AUTHORIZATION
    assert vp.calls == []
    assert events.put_events_calls == []


def test_malformed_source_fails_closed_with_403(vp: FakePolicyClient) -> None:
    events = FakeEventBridge()
    deps.set_events(events)
    with use_caller(M2M_DEMO), pytest.raises(TmfApiError) as excinfo:
        publish_business(_request(_envelope(source="urn:galaxy:UPPER!")))
    assert excinfo.value.kind is TmfErrorKind.AUTHORIZATION
    assert events.put_events_calls == []


def test_policy_outage_fails_closed(vp: FakePolicyClient, dsql: Any) -> None:
    # A policy-service outage is a fail-closed 503 (never an allow), and no
    # PutEvents call happens.
    vp.raises = RuntimeError("VP unavailable")
    events = FakeEventBridge()
    deps.set_events(events)
    with use_caller(M2M_DEMO), pytest.raises(TmfApiError) as excinfo:
        publish_business(_request(_envelope()))
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert events.put_events_calls == []
