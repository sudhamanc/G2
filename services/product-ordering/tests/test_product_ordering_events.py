"""Unit tests for :mod:`product_ordering.events` (task 5.1).

Covers the envelope per event type (subject / extensions / type), the
outbox row written **in the same transaction** as the state change, the
immediate-cancel three-row case, publish-failure absorption and no event on
any 409 path.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]
from galaxy_common.events import HubPublishError, build_envelope
from galaxy_common.secrets import SecretLeakError, assert_no_secrets
from galaxy_common.testing import make_api_event
from product_ordering_fakedb import FakeDSQL

from product_ordering import deps, events, router

ORDER_ID = "a1b2c3d4-0000-4000-8000-000000000001"
BASE = "/tmf-api/productOrderingManagement/v5"
ATTRIBUTE_VALUE_CHANGE = "ProductOrderAttributeValueChangeEvent"
CONTRACT_PATH = (
    Path(__file__).resolve().parents[3]
    / "contracts"
    / "asyncapi"
    / "product-ordering.yaml"
)


# --------------------------------------------------------------------------
# Envelope construction (pure)
# --------------------------------------------------------------------------


def test_create_event_envelope() -> None:
    spec = events.create_event_spec(
        order_id=ORDER_ID, resource={"id": ORDER_ID, "state": "acknowledged"}
    )
    assert spec.component == "product-ordering"
    assert spec.event_type == "ProductOrderCreateEvent"
    assert spec.subject == ORDER_ID
    assert spec.order_id == ORDER_ID
    envelope = build_envelope(spec, correlation_id="corr-1")
    assert envelope["type"] == "galaxy.product-ordering.ProductOrderCreateEvent"
    assert envelope["source"] == "urn:galaxy:product-ordering"
    assert envelope["subject"] == ORDER_ID
    assert envelope["orderid"] == ORDER_ID
    assert envelope["correlationid"] == "corr-1"
    assert envelope["data"]["eventId"] == envelope["id"]
    assert envelope["data"]["event"]["productOrder"]["id"] == ORDER_ID


def test_state_change_event_envelope() -> None:
    spec = events.state_change_spec(order_id=ORDER_ID, state="inProgress")
    envelope = build_envelope(spec, correlation_id="corr-1")
    assert envelope["type"] == "galaxy.product-ordering.ProductOrderStateChangeEvent"
    assert envelope["subject"] == ORDER_ID
    assert envelope["orderid"] == ORDER_ID
    assert envelope["data"]["event"]["productOrder"] == {
        "id": ORDER_ID,
        "state": "inProgress",
    }


def test_cancel_event_envelopes() -> None:
    create = events.cancel_create_spec(
        order_id=ORDER_ID,
        cancellation_id="c-1",
        creation_date="2026-12-06T19:00:00+00:00",
    )
    envelope = build_envelope(create, correlation_id="corr-1")
    assert envelope["type"] == "galaxy.product-ordering.CancelProductOrderCreateEvent"
    assert envelope["subject"] == ORDER_ID  # order-scoped, even for cancellations
    assert envelope["orderid"] == ORDER_ID
    body = envelope["data"]["event"]["cancelProductOrder"]
    assert body["id"] == "c-1"
    assert body["state"] == "acknowledged"
    assert body["productOrder"] == {"id": ORDER_ID}

    change = events.cancel_state_change_spec(
        order_id=ORDER_ID, cancellation_id="c-1", state="done"
    )
    envelope = build_envelope(change, correlation_id="corr-1")
    assert (
        envelope["type"] == "galaxy.product-ordering.CancelProductOrderStateChangeEvent"
    )
    assert envelope["data"]["event"]["cancelProductOrder"]["state"] == "done"


# --------------------------------------------------------------------------
# ProductOrderAttributeValueChangeEvent (add-four-date-model, task 2.2)
# --------------------------------------------------------------------------

_JSON_TYPES: dict[str, tuple[type[Any], ...]] = {
    "object": (dict,),
    "array": (list,),
    "string": (str,),
    "null": (type(None),),
}


def _type_matches(instance: Any, expected: Any) -> bool:
    names = expected if isinstance(expected, list) else [expected]
    return any(isinstance(instance, _JSON_TYPES[name]) for name in names)


def _schema_errors(instance: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    """Minimal JSON-Schema check for the keywords used by the AsyncAPI body
    schema (``type``, ``required``, ``properties``, ``items``, ``enum``,
    ``format: date-time``)."""
    errors: list[str] = []
    expected = schema.get("type")
    if expected is not None and not _type_matches(instance, expected):
        return [f"{path}: {instance!r} is not of type {expected}"]
    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: {instance!r} is not in {schema['enum']}")
    if schema.get("format") == "date-time" and isinstance(instance, str):
        try:
            parsed = datetime.fromisoformat(instance)
        except ValueError:
            errors.append(f"{path}: {instance!r} is not a date-time")
        else:
            if parsed.tzinfo is None:
                errors.append(f"{path}: {instance!r} has no timezone offset")
    if isinstance(instance, dict):
        for required in schema.get("required", []):
            if required not in instance:
                errors.append(f"{path}: missing required property {required!r}")
        for name, sub in schema.get("properties", {}).items():
            if name in instance:
                errors.extend(_schema_errors(instance[name], sub, f"{path}.{name}"))
    if isinstance(instance, list) and "items" in schema:
        for index, item in enumerate(instance):
            errors.extend(_schema_errors(item, schema["items"], f"{path}[{index}]"))
    return errors


def _contract_body_schema() -> dict[str, Any]:
    document: dict[str, Any] = yaml.safe_load(CONTRACT_PATH.read_text("utf-8"))
    schema: dict[str, Any] = document["components"]["schemas"][
        "ProductOrderAttributeValueChangeEventBody"
    ]
    return schema


def test_attribute_value_change_event_envelope() -> None:
    spec = events.attribute_value_change_spec(
        order_id=ORDER_ID,
        expected_completion_date="2027-02-20T00:00:00+00:00",
        requested_completion_date="2027-03-31T00:00:00+00:00",
        changed_fields=["expectedCompletionDate"],
    )
    assert spec.component == "product-ordering"
    assert spec.event_type == ATTRIBUTE_VALUE_CHANGE
    assert spec.subject == ORDER_ID
    assert spec.order_id == ORDER_ID
    envelope = build_envelope(spec, correlation_id="corr-1")
    assert envelope["specversion"] == "1.0"
    assert (
        envelope["type"]
        == "galaxy.product-ordering.ProductOrderAttributeValueChangeEvent"
    )
    assert envelope["source"] == "urn:galaxy:product-ordering"
    assert envelope["subject"] == ORDER_ID
    assert envelope["orderid"] == ORDER_ID
    assert envelope["correlationid"] == "corr-1"
    assert envelope["data"]["eventId"] == envelope["id"]
    assert envelope["data"]["eventType"] == ATTRIBUTE_VALUE_CHANGE
    # Body carries ONLY id, the two dates and changedFields.
    assert envelope["data"]["event"]["productOrder"] == {
        "id": ORDER_ID,
        "expectedCompletionDate": "2027-02-20T00:00:00+00:00",
        "requestedCompletionDate": "2027-03-31T00:00:00+00:00",
        "changedFields": ["expectedCompletionDate"],
    }


def test_attribute_value_change_event_carries_an_unset_date_as_null() -> None:
    spec = events.attribute_value_change_spec(
        order_id=ORDER_ID,
        expected_completion_date=None,
        requested_completion_date="2027-04-15T00:00:00+00:00",
        changed_fields=["requestedCompletionDate"],
    )
    body = build_envelope(spec, correlation_id="corr-2")["data"]["event"][
        "productOrder"
    ]
    assert body["expectedCompletionDate"] is None
    assert body["requestedCompletionDate"] == "2027-04-15T00:00:00+00:00"
    assert body["changedFields"] == ["requestedCompletionDate"]


def test_attribute_value_change_body_validates_against_the_asyncapi_contract() -> None:
    """The built body validates against the contract's
    ``ProductOrderAttributeValueChangeEventBody`` schema."""
    schema = _contract_body_schema()
    cases: tuple[tuple[str | None, str | None, list[str]], ...] = (
        (
            "2027-02-20T00:00:00+00:00",
            "2027-03-31T00:00:00+00:00",
            ["expectedCompletionDate"],
        ),
        (None, "2027-04-15T00:00:00+00:00", ["requestedCompletionDate"]),
        (
            "2027-02-20T00:00:00Z",
            "2027-03-31T00:00:00Z",
            ["expectedCompletionDate", "requestedCompletionDate"],
        ),
    )
    for expected, requested, changed in cases:
        spec = events.attribute_value_change_spec(
            order_id=ORDER_ID,
            expected_completion_date=expected,
            requested_completion_date=requested,
            changed_fields=changed,
        )
        envelope = build_envelope(spec, correlation_id="corr-1")
        errors = _schema_errors(envelope["data"]["event"], schema)
        assert errors == [], errors


# --------------------------------------------------------------------------
# Outbox rows in the same transaction
# --------------------------------------------------------------------------


def test_outbox_row_written_in_the_same_transaction() -> None:
    conn = FakeDSQL()
    row = events.write_state_change_event(
        conn, order_id=ORDER_ID, state="inProgress", correlation_id="corr-1"
    )
    # The row is in the outbox table on the SAME connection (same transaction).
    outbox = conn.tables["product_ordering_outbox"]
    assert len(outbox) == 1
    assert outbox[0]["id"] == row.id
    payload = outbox[0]["payload"]
    assert payload["id"] == row.id  # row id == envelope eventId
    assert payload["subject"] == ORDER_ID


def test_attribute_value_change_event_writes_the_outbox_row_and_passes_the_guard(
    dsql: Any,
) -> None:
    """The same-transaction outbox write and the fail-closed
    ``assert_no_secrets`` guard on the built envelope."""
    row = events.write_attribute_value_change_event(
        dsql,
        order_id=ORDER_ID,
        expected_completion_date="2027-02-20T00:00:00+00:00",
        requested_completion_date=None,
        changed_fields=["expectedCompletionDate"],
        correlation_id="corr-1",
    )
    outbox = dsql.tables["product_ordering_outbox"]
    assert len(outbox) == 1
    assert outbox[0]["id"] == row.id
    assert outbox[0]["aggregate_id"] == ORDER_ID
    assert outbox[0]["event_type"] == ATTRIBUTE_VALUE_CHANGE
    envelope = outbox[0]["payload"]
    assert envelope == row.envelope
    assert envelope["type"] == (
        "galaxy.product-ordering.ProductOrderAttributeValueChangeEvent"
    )
    assert envelope["data"]["event"]["productOrder"]["changedFields"] == [
        "expectedCompletionDate"
    ]
    # The legitimate envelope passes the guard explicitly.
    assert_no_secrets(envelope, context="event envelope")

    # A secret-shaped extension is refused BEFORE any row is written.
    with pytest.raises(SecretLeakError):
        events.write_attribute_value_change_event(
            dsql,
            order_id=ORDER_ID,
            expected_completion_date="2027-02-20T00:00:00+00:00",
            requested_completion_date=None,
            changed_fields=["expectedCompletionDate"],
            correlation_id="Bearer abcdefghijklmnopqrstuvwxyz",
        )
    assert len(dsql.tables["product_ordering_outbox"]) == 1


def test_immediate_cancel_writes_three_rows_in_one_transaction() -> None:
    conn = FakeDSQL()
    rows = [
        events.write_cancel_create_event(
            conn,
            order_id=ORDER_ID,
            cancellation_id="c-1",
            creation_date="2026-12-06T19:00:00+00:00",
            correlation_id="corr-1",
        ),
        events.write_cancel_state_change_event(
            conn,
            order_id=ORDER_ID,
            cancellation_id="c-1",
            state="done",
            correlation_id="corr-1",
        ),
        events.write_state_change_event(
            conn, order_id=ORDER_ID, state="cancelled", correlation_id="corr-1"
        ),
    ]
    outbox = conn.tables["product_ordering_outbox"]
    assert len(outbox) == 3
    types = [row["payload"]["type"] for row in outbox]  # fakedb parses jsonb on write
    assert types == [
        "galaxy.product-ordering.CancelProductOrderCreateEvent",
        "galaxy.product-ordering.CancelProductOrderStateChangeEvent",
        "galaxy.product-ordering.ProductOrderStateChangeEvent",
    ]
    assert len(rows) == 3


# --------------------------------------------------------------------------
# Publish ordering (failure absorbed)
# --------------------------------------------------------------------------


class _RecordingPublisher:
    def __init__(self, raises: Exception | None = None) -> None:
        self.published: list[dict[str, Any]] = []
        self.raises = raises

    def publish(self, envelope: dict[str, Any]) -> None:
        if self.raises is not None:
            raise self.raises
        self.published.append(envelope)


class _Provider:
    def __init__(self, conn: Any) -> None:
        self.conn = conn

    def connect(self) -> Any:
        return self.conn

    def invalidate(self, conn: Any) -> None:
        pass


def test_publish_marks_rows_published() -> None:
    conn = FakeDSQL()
    row = events.write_state_change_event(
        conn, order_id=ORDER_ID, state="inProgress", correlation_id="corr-1"
    )
    deps.set_publisher(_RecordingPublisher())
    events.publish_rows([row], provider=_Provider(conn))
    assert conn.tables["product_ordering_outbox"][0]["published_at"] is not None


def test_publish_failure_is_absorbed() -> None:
    """A hub publish failure never raises — the row stays unpublished and the
    sweeper recovers it (the response is unaffected)."""
    conn = FakeDSQL()
    row = events.write_state_change_event(
        conn, order_id=ORDER_ID, state="inProgress", correlation_id="corr-1"
    )
    deps.set_publisher(_RecordingPublisher(raises=HubPublishError(500, "hub down")))
    # Must not raise.
    events.publish_rows([row], provider=_Provider(conn))
    # The row stays unpublished for the sweeper.
    assert conn.tables["product_ordering_outbox"][0].get("published_at") is None


def test_no_event_on_a_rejected_transition(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    """The 409 path writes nothing: a report from a final state produces no
    outbox row and no publish."""
    from product_ordering_principals import ORDER_OPERATIONS

    as_caller(ORDER_OPERATIONS)
    order_id = str(uuid.uuid4())
    dsql.seed(
        "product_order",
        [
            {
                "id": order_id,
                "external_id": None,
                "state": "completed",
                "category": None,
                "description": None,
                "priority": None,
                "requested_start_date": None,
                "requested_completion_date": None,
                "order_payload": {"@type": "ProductOrder"},
                "created_at": "2026-12-06T18:00:00+00:00",
                "updated_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/productOrder/{order_id}/fulfillmentStatusReport",
            headers={"Idempotency-Key": "key-1"},
            body={"signal": "firstActivity"},
        ),
        None,
    )
    assert result["statusCode"] == 409
    assert dsql.tables.get("product_ordering_outbox", []) == []
    assert publisher.published == []
