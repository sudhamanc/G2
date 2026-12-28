"""Unit tests for ``events.py`` — the ten ``galaxy.orchestration.*`` event
types (the seven delivered in task 5.1 plus the three add-four-date-model
types: ``PlanItemDateChangeEvent``, ``PlanItemAtRiskRaisedEvent`` and
``PlanItemAtRiskClearedEvent``).

Covers the verify criteria:

- the envelope per event type (``type``/``subject``/``orderid``/
  ``correlationid``/``data.eventId`` == envelope ``id``) for **all ten**
  produced events, and every envelope validates against its message payload
  and body schema in ``contracts/asyncapi/orchestration.yaml``;
- the same-transaction outbox write (the state change and the event row
  commit atomically; a rollback stores nothing);
- exactly-one semantics — the D13/m-1104 milestone rule as a pure function
  (a named step publishes exactly one ``PlanMilestoneReachedEvent`` naming
  it; an unnamed step publishes none);
- **no event on any 400/403/404/409 path** (a rejected command raises before
  any outbox row is written and publishes nothing);
- a sentinel-secret ``caplog`` test proving the secret appears in no log
  record and no event payload (TM-ORCH-11 — ``assert_no_secrets`` on every
  envelope before the row write);
- the post-commit publish ordering: publish with absorbed failure, the row
  marked published on success (the sweeper recovers anything unpublished).
"""

from __future__ import annotations

import functools
import logging
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

from galaxy_common import db
from galaxy_common.events import HubPublishError, build_envelope
from galaxy_common.secrets import SecretLeakError
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from orchestration import commands, deps, events, repository

from .conftest import (
    ITEM_ID,
    PLAN_ID,
    PRODUCT_ORDER_ID,
    SERVICE_ORDER_ID,
    TASK_ID,
    seed_fallout_task,
    seed_item,
    seed_plan,
)
from .fakedb import FakeDSQL, FakeDSQLProvider
from .principals import ORDER_OPERATIONS, PM

BASE = "/tmf-api/processFlowManagement/v4"
CORR = "corr-abc-123"
DUE_DATE = datetime(2026, 12, 20, 0, 0, 0, tzinfo=UTC)

ROOT = Path(__file__).resolve().parents[3]
ORCHESTRATION_CONTRACT = ROOT / "contracts" / "asyncapi" / "orchestration.yaml"
EVENT_HUB_CONTRACT = ROOT / "contracts" / "asyncapi" / "event-hub.yaml"

#: The ten produced event types (contracts/asyncapi/orchestration.yaml).
TEN_EVENT_TYPES = (
    "OrchestrationPlanCreateEvent",
    "OrchestrationPlanStateChangeEvent",
    "PlanItemStateChangeEvent",
    "PlanItemFalloutEvent",
    "PlanJeopardyRaisedEvent",
    "PlanJeopardyClearedEvent",
    "PlanMilestoneReachedEvent",
    "PlanItemDateChangeEvent",
    "PlanItemAtRiskRaisedEvent",
    "PlanItemAtRiskClearedEvent",
)


def plan_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": PLAN_ID,
        "state": "active",
        "service_order_id": SERVICE_ORDER_ID,
        "product_order_id": PRODUCT_ORDER_ID,
        "generation": 1,
    }
    row.update(overrides)
    return row


def item_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": ITEM_ID,
        "plan_id": PLAN_ID,
        "product_order_id": PRODUCT_ORDER_ID,
        "state": "completed",
        "attempt": 1,
        "execution_generation": 1,
        "step_id": "activate-security",
        "site_id": None,
        "due_date": DUE_DATE,
    }
    row.update(overrides)
    return row


def fallout_task_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": TASK_ID,
        "failure_reason": "target reported state: rejected after 5 attempts",
        "failure_code": "target-4xx",
        "attempts": 5,
    }
    row.update(overrides)
    return row


def write(spec: Any, conn: FakeDSQL) -> dict[str, Any]:
    """Write the spec's outbox row and return the stored envelope."""
    row = events.write_outbox(conn, spec, correlation_id=CORR)
    stored = conn.tables["orchestration_outbox"][-1]
    assert stored["payload"] == row.envelope
    return row.envelope


def assert_envelope_invariants(
    envelope: dict[str, Any], *, event_type: str, subject: str
) -> None:
    """The envelope invariants every one of the seven events carries
    (contracts/asyncapi/orchestration.yaml › the platform envelope)."""
    assert envelope["specversion"] == "1.0"
    assert envelope["type"] == f"galaxy.orchestration.{event_type}"
    assert envelope["source"] == "urn:galaxy:orchestration"
    assert envelope["subject"] == subject
    assert envelope["datacontenttype"] == "application/json"
    # Both extensions always present — every event is order-scoped.
    assert envelope["correlationid"] == CORR
    assert envelope["orderid"] == PRODUCT_ORDER_ID
    # One id: envelope id == data.eventId == the outbox row id.
    assert envelope["data"]["eventId"] == envelope["id"]
    assert envelope["data"]["eventType"] == event_type
    assert envelope["data"]["correlationId"] == CORR


# ==========================================================================
# Contract validation against contracts/asyncapi/orchestration.yaml
# ==========================================================================

_JSON_TYPES: dict[str, tuple[type, ...]] = {
    "object": (dict,),
    "string": (str,),
    "boolean": (bool,),
    "integer": (int,),
    "number": (int, float),
    "array": (list,),
    "null": (type(None),),
}


@functools.cache
def _contract_docs() -> tuple[dict[str, Any], dict[str, Any]]:
    orch = yaml.safe_load(ORCHESTRATION_CONTRACT.read_text())
    hub = yaml.safe_load(EVENT_HUB_CONTRACT.read_text())
    return orch, hub


def _lookup(doc: dict[str, Any], pointer: str) -> Any:
    current: Any = doc
    for part in pointer[2:].split("/"):
        current = current[part.replace("~1", "/").replace("~0", "~")]
    return current


def _resolve_refs(node: Any, orch: dict[str, Any], hub: dict[str, Any]) -> Any:
    """Inline every ``$ref`` (``#/`` within orchestration.yaml,
    ``./event-hub.yaml#/`` within the platform contract)."""
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str):
            if ref.startswith("#/"):
                target = _lookup(orch, ref)
            elif ref.startswith("./event-hub.yaml#/"):
                target = _lookup(hub, "#/" + ref.split("#/", 1)[1])
            else:  # pragma: no cover — the contracts carry no other ref form
                raise AssertionError(f"unsupported $ref: {ref}")
            resolved = _resolve_refs(target, orch, hub)
            merged = {
                k: _resolve_refs(v, orch, hub) for k, v in node.items() if k != "$ref"
            }
            if isinstance(resolved, dict) and merged:
                return {**resolved, **merged}
            return resolved
        return {k: _resolve_refs(v, orch, hub) for k, v in node.items()}
    if isinstance(node, list):
        return [_resolve_refs(item, orch, hub) for item in node]
    return node


def _type_matches(instance: Any, type_name: str) -> bool:
    if type_name in {"integer", "number"} and isinstance(instance, bool):
        return False
    return isinstance(instance, _JSON_TYPES[type_name])


def _validate(schema: dict[str, Any], instance: Any, path: str = "$") -> list[str]:
    """Validate the JSON Schema subset the AsyncAPI contracts use (type,
    required, properties, const, enum, format, min/maxLength, minimum,
    allOf, additionalProperties, with $refs already resolved)."""
    errors: list[str] = []
    if "const" in schema and instance != schema["const"]:
        errors.append(f"{path}: {instance!r} != const {schema['const']!r}")
    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: {instance!r} not in {schema['enum']!r}")
    if "type" in schema:
        declared = (
            schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        )
        if not any(_type_matches(instance, t) for t in declared):
            errors.append(
                f"{path}: expected one of {declared}, got {type(instance).__name__}"
            )
            return errors
    if "allOf" in schema:
        for subschema in schema["allOf"]:
            errors.extend(_validate(subschema, instance, path))
    if isinstance(instance, dict):
        for key in schema.get("required", []):
            if key not in instance:
                errors.append(f"{path}: missing required {key!r}")
        properties = schema.get("properties", {})
        for key, subschema in properties.items():
            if key in instance:
                errors.extend(_validate(subschema, instance[key], f"{path}.{key}"))
        additional = schema.get("additionalProperties", True)
        if additional is False:
            for key in instance:
                if key not in properties:
                    errors.append(f"{path}: unexpected property {key!r}")
        elif isinstance(additional, dict):
            for key, value in instance.items():
                if key not in properties:
                    errors.extend(_validate(additional, value, f"{path}.{key}"))
    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < schema["minLength"]:
            errors.append(f"{path}: shorter than minLength {schema['minLength']}")
        if "maxLength" in schema and len(instance) > schema["maxLength"]:
            errors.append(f"{path}: longer than maxLength {schema['maxLength']}")
        fmt = schema.get("format")
        if fmt == "uuid":
            try:
                uuid.UUID(instance)
            except ValueError:
                errors.append(f"{path}: not a uuid: {instance!r}")
        elif fmt == "date-time":
            try:
                datetime.fromisoformat(instance)
            except ValueError:
                errors.append(f"{path}: not a date-time: {instance!r}")
        elif fmt is not None:  # pragma: no cover — contracts use uuid/date-time
            errors.append(f"{path}: unsupported format {fmt!r}")
    if (
        isinstance(instance, (int, float))
        and not isinstance(instance, bool)
        and "minimum" in schema
        and instance < schema["minimum"]
    ):
        errors.append(f"{path}: below minimum {schema['minimum']}")
    return errors


def assert_matches_contract(envelope: dict[str, Any], event_type: str) -> None:
    """The envelope validates against the message payload schema, and its
    ``data.event`` body against the named body schema."""
    orch, hub = _contract_docs()
    message = orch["components"]["messages"][event_type]
    payload_schema = _resolve_refs(message["payload"], orch, hub)
    errors = _validate(payload_schema, envelope)
    assert not errors, f"{event_type} violates the AsyncAPI payload schema: {errors}"


def assert_body_matches_contract(envelope: dict[str, Any], body_schema: str) -> None:
    """The event body validates against ``components.schemas[body_schema]``."""
    orch, hub = _contract_docs()
    schema = _resolve_refs(orch["components"]["schemas"][body_schema], orch, hub)
    errors = _validate(schema, envelope["data"]["event"])
    assert not errors, f"body violates {body_schema}: {errors}"


# ==========================================================================
# The envelope per event type (all ten)
# ==========================================================================


def test_plan_create_event_envelope(dsql: Any) -> None:
    envelope = write(events.plan_create_spec(plan_row()), dsql)
    assert_envelope_invariants(
        envelope, event_type="OrchestrationPlanCreateEvent", subject=PLAN_ID
    )
    body = envelope["data"]["event"]["orchestrationPlan"]
    assert body["id"] == PLAN_ID
    assert body["@type"] == "ProcessFlow"
    assert body["state"] == "active"
    assert body["serviceOrderId"] == SERVICE_ORDER_ID
    assert body["productOrderId"] == PRODUCT_ORDER_ID
    assert body["generation"] == 1


def test_plan_state_change_event_envelope(dsql: Any) -> None:
    envelope = write(
        events.plan_state_change_spec(
            plan_row(state="completed"), previous_state="active"
        ),
        dsql,
    )
    assert_envelope_invariants(
        envelope, event_type="OrchestrationPlanStateChangeEvent", subject=PLAN_ID
    )
    body = envelope["data"]["event"]["orchestrationPlan"]
    assert body == {
        "id": PLAN_ID,
        "state": "completed",
        "previousState": "active",
        "generation": 1,
    }


def test_item_state_change_event_envelope(dsql: Any) -> None:
    envelope = write(
        events.item_state_change_spec(
            item_row(state="completed"), previous_state="waiting", past_ponr=True
        ),
        dsql,
    )
    assert_envelope_invariants(
        envelope, event_type="PlanItemStateChangeEvent", subject=ITEM_ID
    )
    body = envelope["data"]["event"]["planItem"]
    assert body["id"] == ITEM_ID
    assert body["planId"] == PLAN_ID
    assert body["state"] == "completed"
    assert body["previousState"] == "waiting"
    assert body["pastPONR"] is True  # only when the transition crossed PONR


def test_item_fallout_event_envelope(dsql: Any) -> None:
    envelope = write(
        events.item_fallout_spec(item_row(state="fallout"), fallout_task_row()), dsql
    )
    assert_envelope_invariants(
        envelope, event_type="PlanItemFalloutEvent", subject=ITEM_ID
    )
    body = envelope["data"]["event"]
    assert body["planItem"] == {
        "id": ITEM_ID,
        "planId": PLAN_ID,
        "state": "fallout",
    }
    assert body["falloutTask"] == {
        "id": TASK_ID,
        "failureReason": "target reported state: rejected after 5 attempts",
        "failureCode": "target-4xx",
        "attempts": 5,
    }


def test_jeopardy_raised_event_envelope(dsql: Any) -> None:
    envelope = write(
        events.jeopardy_raised_spec(item_row(jeopardy=True), reason="wait-timeout"),
        dsql,
    )
    assert_envelope_invariants(
        envelope, event_type="PlanJeopardyRaisedEvent", subject=ITEM_ID
    )
    body = envelope["data"]["event"]["planItem"]
    assert body["id"] == ITEM_ID
    assert body["planId"] == PLAN_ID
    assert body["jeopardy"] is True
    assert body["reason"] == "wait-timeout"
    assert body["dueDate"] == DUE_DATE.isoformat()


def test_jeopardy_cleared_event_envelope(dsql: Any) -> None:
    envelope = write(
        events.jeopardy_cleared_spec(item_row(), reason="completed-within-due-date"),
        dsql,
    )
    assert_envelope_invariants(
        envelope, event_type="PlanJeopardyClearedEvent", subject=ITEM_ID
    )
    body = envelope["data"]["event"]["planItem"]
    assert body["jeopardy"] is False
    assert body["reason"] == "completed-within-due-date"


def test_item_state_change_carries_product_order_item_id(dsql: Any) -> None:
    """``PlanItemStateChangeEventBody`` gains ``productOrderItemId`` — the
    project-management projection join key (add-four-date-model)."""
    envelope = write(
        events.item_state_change_spec(
            item_row(state="completed", product_order_item_id="1"),
            previous_state="waiting",
        ),
        dsql,
    )
    body = envelope["data"]["event"]["planItem"]
    assert body["productOrderItemId"] == "1"
    assert_matches_contract(envelope, "PlanItemStateChangeEvent")
    assert_body_matches_contract(envelope, "PlanItemStateChangeEventBody")


def test_item_fallout_carries_product_order_item_id(dsql: Any) -> None:
    """``PlanItemFalloutEventBody`` gains ``productOrderItemId``."""
    envelope = write(
        events.item_fallout_spec(
            item_row(state="fallout", product_order_item_id="1"), fallout_task_row()
        ),
        dsql,
    )
    body = envelope["data"]["event"]["planItem"]
    assert body["productOrderItemId"] == "1"
    assert_matches_contract(envelope, "PlanItemFalloutEvent")
    assert_body_matches_contract(envelope, "PlanItemFalloutEventBody")


def test_jeopardy_raised_carries_product_order_item_id_and_sla_basis_date(
    dsql: Any,
) -> None:
    """``PlanJeopardyEventBody`` gains ``productOrderItemId`` and
    ``slaBasisDate`` (add-four-date-model); ``dueDate`` stays the
    requested-date alias."""
    item = item_row(
        product_order_item_id="1",
        sla_basis_date=datetime(2027, 2, 20, 0, 0, tzinfo=UTC),
    )
    envelope = write(
        events.jeopardy_raised_spec(item, reason="forecast-slippage"), dsql
    )
    body = envelope["data"]["event"]["planItem"]
    assert body["productOrderItemId"] == "1"
    assert body["slaBasisDate"] == "2027-02-20T00:00:00+00:00"
    assert body["dueDate"] == DUE_DATE.isoformat()
    assert body["reason"] == "forecast-slippage"
    assert_matches_contract(envelope, "PlanJeopardyRaisedEvent")
    assert_body_matches_contract(envelope, "PlanJeopardyEventBody")


def test_jeopardy_cleared_carries_product_order_item_id_and_sla_basis_date(
    dsql: Any,
) -> None:
    item = item_row(
        product_order_item_id="1",
        sla_basis_date=datetime(2027, 2, 20, 0, 0, tzinfo=UTC),
    )
    envelope = write(
        events.jeopardy_cleared_spec(item, reason="overdue-basis-arrived"), dsql
    )
    body = envelope["data"]["event"]["planItem"]
    assert body["productOrderItemId"] == "1"
    assert body["slaBasisDate"] == "2027-02-20T00:00:00+00:00"
    assert body["reason"] == "overdue-basis-arrived"
    assert_matches_contract(envelope, "PlanJeopardyClearedEvent")
    assert_body_matches_contract(envelope, "PlanJeopardyEventBody")


@pytest.mark.parametrize(
    "reason",
    [
        "wait-timeout",
        "sweeper-threshold",
        "forecast-slippage",
        "order-held",
        "fallout",
        "hold-released",
        "recovered",
        "overdue-basis-arrived",
        "completed-within-due-date",
        "due-date-arrived",
    ],
)
def test_jeopardy_events_carry_the_grown_reason_vocabulary(reason: str) -> None:
    """The add-four-date-model jeopardy reason vocabulary is carried verbatim
    by both builders and validates against the contract."""
    item = item_row(
        product_order_item_id="1",
        sla_basis_date=datetime(2027, 2, 20, 0, 0, tzinfo=UTC),
    )
    for spec, contract_event in (
        (events.jeopardy_raised_spec(item, reason=reason), "PlanJeopardyRaisedEvent"),
        (events.jeopardy_cleared_spec(item, reason=reason), "PlanJeopardyClearedEvent"),
    ):
        body = spec.event["planItem"]
        assert body["reason"] == reason
        assert body["productOrderItemId"] == "1"
        assert body["slaBasisDate"] == "2027-02-20T00:00:00+00:00"
        assert_matches_contract(
            build_envelope(spec, correlation_id=CORR), contract_event
        )


def test_milestone_event_envelope(dsql: Any) -> None:
    envelope = write(
        events.milestone_reached_spec(item_row(step_name="Service live")), dsql
    )
    assert_envelope_invariants(
        envelope, event_type="PlanMilestoneReachedEvent", subject=ITEM_ID
    )
    body = envelope["data"]["event"]
    assert body["planItem"] == {"id": ITEM_ID, "planId": PLAN_ID}
    # D13/m-1104: the milestone is the step's name, with the step id.
    assert body["milestone"] == {"name": "Service live", "stepId": "activate-security"}


def _new_date_item(**overrides: Any) -> dict[str, Any]:
    """A plan-item row carrying the add-four-date-model columns."""
    row: dict[str, Any] = item_row(
        product_order_item_id="1",
        site_id="site-a",
        requested_date=datetime(2027, 3, 31, 0, 0, tzinfo=UTC),
        committed_date=datetime(2027, 2, 20, 0, 0, tzinfo=UTC),
        forecast_date=datetime(2027, 2, 25, 0, 0, tzinfo=UTC),
        actual_date=None,
        sla_basis_date=datetime(2027, 2, 20, 0, 0, tzinfo=UTC),
        sla_basis_source="committed",
        derived_status="atRisk",
    )
    row.update(overrides)
    return row


def test_item_date_change_event_envelope(dsql: Any) -> None:
    """``PlanItemDateChangeEvent`` (add-four-date-model): subject the item
    id, the post-change four dates plus SLA basis and source and derived
    status (asyncapi › PlanItemDateChangeEventBody)."""
    item = _new_date_item(
        forecast_date=datetime(2027, 2, 20, 0, 0, tzinfo=UTC),
        derived_status="onTrack",
    )
    envelope = write(events.item_date_change_spec(item), dsql)
    assert_envelope_invariants(
        envelope, event_type="PlanItemDateChangeEvent", subject=ITEM_ID
    )
    body = envelope["data"]["event"]["planItem"]
    assert body == {
        "id": ITEM_ID,
        "planId": PLAN_ID,
        "productOrderItemId": "1",
        "siteId": "site-a",
        "requestedDate": "2027-03-31T00:00:00+00:00",
        "committedDate": "2027-02-20T00:00:00+00:00",
        "forecastDate": "2027-02-20T00:00:00+00:00",
        "actualDate": None,
        "slaBasisDate": "2027-02-20T00:00:00+00:00",
        "slaBasisSource": "committed",
        "derivedStatus": "onTrack",
    }
    assert_matches_contract(envelope, "PlanItemDateChangeEvent")
    assert_body_matches_contract(envelope, "PlanItemDateChangeEventBody")


def test_item_date_change_event_nulls_unset_dates(dsql: Any) -> None:
    """Post-change values: a date that is unset is carried as null."""
    item = item_row(product_order_item_id="1")
    envelope = write(events.item_date_change_spec(item), dsql)
    body = envelope["data"]["event"]["planItem"]
    for key in (
        "requestedDate",
        "committedDate",
        "forecastDate",
        "actualDate",
        "slaBasisDate",
        "slaBasisSource",
        "derivedStatus",
    ):
        assert key in body
        assert body[key] is None, key
    assert "siteId" not in body  # present only for site-scoped items
    assert_matches_contract(envelope, "PlanItemDateChangeEvent")
    assert_body_matches_contract(envelope, "PlanItemDateChangeEventBody")


def test_item_at_risk_raised_event_envelope(dsql: Any) -> None:
    """``PlanItemAtRiskRaisedEvent`` (add-four-date-model): subject the item
    id, atRisk true, the forecast and SLA basis evaluated and the transition
    reason (asyncapi › PlanItemAtRiskEventBody)."""
    envelope = write(
        events.item_at_risk_raised_spec(_new_date_item(), reason="forecast-past-basis"),
        dsql,
    )
    assert_envelope_invariants(
        envelope, event_type="PlanItemAtRiskRaisedEvent", subject=ITEM_ID
    )
    body = envelope["data"]["event"]["planItem"]
    assert body == {
        "id": ITEM_ID,
        "planId": PLAN_ID,
        "productOrderItemId": "1",
        "siteId": "site-a",
        "atRisk": True,
        "forecastDate": "2027-02-25T00:00:00+00:00",
        "slaBasisDate": "2027-02-20T00:00:00+00:00",
        "derivedStatus": "atRisk",
        "reason": "forecast-past-basis",
    }
    assert_matches_contract(envelope, "PlanItemAtRiskRaisedEvent")
    assert_body_matches_contract(envelope, "PlanItemAtRiskEventBody")


def test_item_at_risk_cleared_event_envelope(dsql: Any) -> None:
    """``PlanItemAtRiskClearedEvent`` (add-four-date-model): subject the item
    id, atRisk false and the clear reason."""
    item = _new_date_item(
        sla_basis_date=datetime(2027, 3, 10, 0, 0, tzinfo=UTC),
        derived_status="onTrack",
    )
    envelope = write(
        events.item_at_risk_cleared_spec(item, reason="committed-date-extended"),
        dsql,
    )
    assert_envelope_invariants(
        envelope, event_type="PlanItemAtRiskClearedEvent", subject=ITEM_ID
    )
    body = envelope["data"]["event"]["planItem"]
    assert body == {
        "id": ITEM_ID,
        "planId": PLAN_ID,
        "productOrderItemId": "1",
        "siteId": "site-a",
        "atRisk": False,
        "forecastDate": "2027-02-25T00:00:00+00:00",
        "slaBasisDate": "2027-03-10T00:00:00+00:00",
        "derivedStatus": "onTrack",
        "reason": "committed-date-extended",
    }
    assert_matches_contract(envelope, "PlanItemAtRiskClearedEvent")
    assert_body_matches_contract(envelope, "PlanItemAtRiskEventBody")


@pytest.mark.parametrize(
    "reason",
    [
        "forecast-past-basis",
        "forecast-within-window",
        "committed-date-extended",
        "basis-arrived-overdue",
        "window-reconfigured",
        "completed",
        "not-applicable",
    ],
)
def test_item_at_risk_events_carry_the_transition_reason(reason: str) -> None:
    """The add-four-date-model At-Risk reason vocabulary is carried verbatim
    by both builders and validates against the contract."""
    raised = events.item_at_risk_raised_spec(_new_date_item(), reason=reason)
    cleared = events.item_at_risk_cleared_spec(_new_date_item(), reason=reason)
    assert raised.event["planItem"]["reason"] == reason
    assert cleared.event["planItem"]["reason"] == reason
    assert_matches_contract(
        build_envelope(raised, correlation_id=CORR), "PlanItemAtRiskRaisedEvent"
    )
    assert_matches_contract(
        build_envelope(cleared, correlation_id=CORR), "PlanItemAtRiskClearedEvent"
    )


def _all_event_specs() -> list[tuple[str, Any]]:
    """The (event type, builder spec) for all ten produced events."""
    item = _new_date_item()
    return [
        ("OrchestrationPlanCreateEvent", events.plan_create_spec(plan_row())),
        (
            "OrchestrationPlanStateChangeEvent",
            events.plan_state_change_spec(
                plan_row(state="completed"), previous_state="active"
            ),
        ),
        (
            "PlanItemStateChangeEvent",
            events.item_state_change_spec(item, previous_state="waiting"),
        ),
        (
            "PlanItemFalloutEvent",
            events.item_fallout_spec(
                item_row(state="fallout", product_order_item_id="1"),
                fallout_task_row(),
            ),
        ),
        (
            "PlanJeopardyRaisedEvent",
            events.jeopardy_raised_spec(item, reason="forecast-slippage"),
        ),
        (
            "PlanJeopardyClearedEvent",
            events.jeopardy_cleared_spec(item, reason="overdue-basis-arrived"),
        ),
        (
            "PlanMilestoneReachedEvent",
            events.milestone_reached_spec(item_row(step_name="Service live")),
        ),
        ("PlanItemDateChangeEvent", events.item_date_change_spec(item)),
        (
            "PlanItemAtRiskRaisedEvent",
            events.item_at_risk_raised_spec(item, reason="forecast-past-basis"),
        ),
        (
            "PlanItemAtRiskClearedEvent",
            events.item_at_risk_cleared_spec(item, reason="committed-date-extended"),
        ),
    ]


@pytest.mark.parametrize("event_type", TEN_EVENT_TYPES)
def test_every_produced_envelope_validates_against_the_contract(
    event_type: str, dsql: Any
) -> None:
    """Every one of the ten produced envelopes passes the secret guard on
    write, carries ``orderid`` and ``correlationid``, and validates against
    its AsyncAPI message payload schema."""
    spec = dict(_all_event_specs())[event_type]
    envelope = write(spec, dsql)
    assert_envelope_invariants(envelope, event_type=event_type, subject=spec.subject)
    assert envelope["orderid"] == PRODUCT_ORDER_ID
    assert envelope["correlationid"] == CORR
    assert_matches_contract(envelope, event_type)


def test_the_module_covers_exactly_the_ten_contracted_types() -> None:
    """Drift guard: the builders cover exactly the ten contracted event
    types — no more, no fewer (contracts/asyncapi/orchestration.yaml)."""
    import inspect
    import re

    source = inspect.getsource(events)
    covered = set(re.findall(r'event_type="([A-Za-z]+)"', source))
    assert covered == set(TEN_EVENT_TYPES)


# ==========================================================================
# Same-transaction outbox write (atomic with the state change)
# ==========================================================================


def test_outbox_row_commits_with_the_state_change(dsql: Any) -> None:
    """The event row is written **inside the caller's transaction**: the
    state change and the row commit atomically."""
    seed_plan(dsql)
    seed_item(dsql, state="pending")

    def work(conn: Any) -> Any:
        repository.update_item_state(conn, ITEM_ID, state="running")
        return events.write_outbox(
            conn,
            events.item_state_change_spec(
                item_row(state="running"), previous_state="pending"
            ),
            correlation_id=CORR,
        )

    row = db.transaction(work, provider=deps.get_provider())
    items = dsql.tables["orchestration_plan_item"]
    outbox = dsql.tables["orchestration_outbox"]
    assert str(items[0]["state"]) == "running"
    assert len(outbox) == 1
    assert outbox[0]["id"] == row.id
    assert outbox[0]["aggregate_id"] == ITEM_ID
    assert outbox[0]["event_type"] == "PlanItemStateChangeEvent"


def test_rollback_stores_no_outbox_row(dsql: Any) -> None:
    """A failed transaction rolls the event row back with the state change —
    nothing is stored, so nothing can be published."""
    seed_plan(dsql)
    seed_item(dsql, state="pending")

    def work(conn: Any) -> Any:
        repository.update_item_state(conn, ITEM_ID, state="running")
        events.write_outbox(
            conn,
            events.item_state_change_spec(
                item_row(state="running"), previous_state="pending"
            ),
            correlation_id=CORR,
        )
        raise RuntimeError("boom after the outbox write")

    with pytest.raises(RuntimeError, match="boom"):
        db.transaction(work, provider=deps.get_provider())
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert str(dsql.tables["orchestration_plan_item"][0]["state"]) == "pending"


# ==========================================================================
# Exactly-one semantics — the milestone rule (D13/m-1104)
# ==========================================================================


def test_named_step_publishes_exactly_one_milestone_event() -> None:
    """A step carrying a non-empty ``name`` is a milestone step: its
    completion yields **exactly one** ``PlanMilestoneReachedEvent`` naming
    the milestone."""
    specs = events.milestone_specs_for_completion(item_row(step_name="Service live"))
    assert len(specs) == 1
    assert specs[0].event_type == "PlanMilestoneReachedEvent"
    assert specs[0].event["milestone"]["name"] == "Service live"
    assert specs[0].subject == ITEM_ID
    assert specs[0].order_id == PRODUCT_ORDER_ID


@pytest.mark.parametrize("step_name", [None, "", "   "])
def test_unnamed_step_publishes_no_milestone_event(step_name: Any) -> None:
    """An unnamed step publishes **no** milestone event (the rule is the
    non-empty ``name``, nothing else)."""
    assert events.milestone_specs_for_completion(item_row(step_name=step_name)) == []


def test_outbox_row_id_is_the_single_event_id(dsql: Any) -> None:
    """One id for the row, the envelope and the payload — consumers dedupe
    on it (exactly-once downstream)."""
    row = events.write_outbox(
        dsql, events.plan_create_spec(plan_row()), correlation_id=CORR
    )
    assert row.id == row.envelope["id"] == row.envelope["data"]["eventId"]
    assert dsql.tables["orchestration_outbox"][0]["id"] == row.id


# ==========================================================================
# No event on any 400/403/404/409 path
# ==========================================================================


@pytest.fixture(autouse=True)
def _authorized(as_caller: Any, vp: Any) -> None:
    as_caller(ORDER_OPERATIONS)


def test_404_publishes_nothing(dsql: Any, publisher: Any) -> None:
    """404 (unknown plan): the command raises before any outbox row is
    written — nothing to publish."""
    with pytest.raises(TmfApiError) as excinfo:
        commands.apply_hold("00000000-0000-4000-8000-0000000000ff")
    assert excinfo.value.kind == TmfErrorKind.NOT_FOUND
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert publisher.published == []


def test_409_publishes_nothing(dsql: Any, publisher: Any) -> None:
    """409 (a completed plan cannot be held): the state guard raises before
    the mutation transaction — nothing is stored, nothing published."""
    seed_plan(dsql, state="completed")
    with pytest.raises(TmfApiError) as excinfo:
        commands.apply_hold(PLAN_ID)
    assert excinfo.value.kind == TmfErrorKind.STATE_CONFLICT
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert publisher.published == []
    # The plan is unchanged.
    assert str(dsql.tables["orchestration_plan"][0]["state"]) == "completed"


def test_403_publishes_nothing(
    dsql: Any, publisher: Any, as_caller: Any, vp: Any, moto_table: Any
) -> None:
    """403 (caller without ``orchestrationCommand``): the gate rejects before
    any state change — no outbox row, nothing published."""
    seed_plan(dsql)
    vp.decision = "IMPLICIT_DENY"
    as_caller(PM)
    result = commands.hold_process_flow_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/processFlow/{PLAN_ID}/hold",
            headers={"Idempotency-Key": "key-1"},
        ),
        None,
    )
    assert result["statusCode"] == 403
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert publisher.published == []
    assert str(dsql.tables["orchestration_plan"][0]["state"]) == "active"


def test_400_publishes_nothing(
    dsql: Any, publisher: Any, fallout_setup: Any, moto_table: Any
) -> None:
    """400 (invalid command payload): validation rejects before any state
    change — no outbox row, nothing published."""
    result = commands.act_on_fallout_task_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/falloutTask/{TASK_ID}/actions",
            headers={"Idempotency-Key": "key-1"},
            body={"action": "explode"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert publisher.published == []


@pytest.fixture
def fallout_setup(dsql: Any) -> None:
    seed_plan(dsql)
    seed_item(dsql, state="fallout", callback_id="cb-1", attempt=1)
    seed_fallout_task(dsql)


# ==========================================================================
# Sentinel secret — never in a log record, never in an event payload
# (TM-ORCH-11: assert_no_secrets on every envelope before the row write)
# ==========================================================================

SENTINEL = "password=SENTINEL-SECRET-VALUE-do-not-leak"


def test_secret_in_event_payload_is_rejected_and_never_logged(
    dsql: Any, caplog: Any
) -> None:
    """A secret-shaped value in the event body (here the fallout reason —
    the redaction backstop) raises ``SecretLeakError`` **before** the row
    write: no outbox row, and the sentinel appears in no log record."""
    caplog.set_level(logging.DEBUG)
    spec = events.item_fallout_spec(
        item_row(state="fallout"), fallout_task_row(failure_reason=SENTINEL)
    )
    with pytest.raises(SecretLeakError):
        events.write_outbox(dsql, spec, correlation_id=CORR)
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert SENTINEL not in caplog.text
    assert "SENTINEL-SECRET-VALUE" not in caplog.text


def test_secret_in_an_extension_is_rejected_too(dsql: Any, caplog: Any) -> None:
    """The guard covers the FULL envelope — a secret placed only in the
    caller-derived ``orderid`` extension is rejected as well."""
    caplog.set_level(logging.DEBUG)
    spec = events.item_state_change_spec(
        item_row(product_order_id=f"token={SENTINEL}"), previous_state="pending"
    )
    with pytest.raises(SecretLeakError):
        events.write_outbox(dsql, spec, correlation_id=CORR)
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert "SENTINEL-SECRET-VALUE" not in caplog.text


def test_secret_in_a_new_event_payload_is_rejected(dsql: Any, caplog: Any) -> None:
    """The guard covers the three add-four-date-model event bodies too — fail
    closed before any row is written, and never log the sentinel."""
    caplog.set_level(logging.DEBUG)
    item = item_row(product_order_item_id=f"token={SENTINEL}")
    specs = [
        events.item_date_change_spec(item),
        events.item_at_risk_raised_spec(item, reason="forecast-past-basis"),
        events.item_at_risk_cleared_spec(item, reason="committed-date-extended"),
    ]
    for spec in specs:
        with pytest.raises(SecretLeakError):
            events.write_outbox(dsql, spec, correlation_id=CORR)
    assert dsql.tables.get("orchestration_outbox", []) == []
    assert "SENTINEL-SECRET-VALUE" not in caplog.text


def _logged_event_ids(caplog: Any) -> set[str]:
    """The ``eventId`` extras across the captured records (the payload never
    is — caplog.text alone would not show extras)."""
    return {
        str(getattr(record, "eventId", ""))
        for record in caplog.records
        if getattr(record, "eventId", None)
    }


def test_publish_failure_logs_carry_no_payload(
    dsql: Any, publisher: Any, caplog: Any
) -> None:
    """The post-commit publish warning logs the event id and the failure
    class — never the envelope (a payload that passed the guard stays out
    of the logs)."""
    caplog.set_level(logging.DEBUG)
    row = events.write_outbox(
        dsql, events.plan_create_spec(plan_row()), correlation_id=CORR
    )
    publisher.raises = HubPublishError(503, "hub unavailable")
    events.publish_rows([row], provider=FakeDSQLProvider(dsql))
    assert "SENTINEL" not in caplog.text
    assert str(row.envelope) not in caplog.text
    assert _logged_event_ids(caplog) == {row.id}  # the id is logged, the payload is not


# ==========================================================================
# Post-commit publish ordering (absorbed failure; sweeper recovery)
# ==========================================================================


def test_publish_rows_publishes_and_marks_published(dsql: Any, publisher: Any) -> None:
    """On success the row is published and marked published (the conditional
    ``published_at`` update — publisher/sweeper races are effect-free)."""
    row = events.write_outbox(
        dsql, events.plan_create_spec(plan_row()), correlation_id=CORR
    )
    events.publish_rows([row], provider=FakeDSQLProvider(dsql))
    assert publisher.published == [row.envelope]
    stored = dsql.tables["orchestration_outbox"][0]
    assert stored["published_at"] is not None


def test_publish_rows_absorbs_hub_publish_error(
    dsql: Any, publisher: Any, caplog: Any
) -> None:
    """A hub rejection never fails the request: the row stays unpublished
    and the sweeper recovers it."""
    caplog.set_level(logging.WARNING)
    row = events.write_outbox(
        dsql, events.plan_create_spec(plan_row()), correlation_id=CORR
    )
    publisher.raises = HubPublishError(400, "InvalidEnvelope")
    events.publish_rows([row], provider=FakeDSQLProvider(dsql))  # must not raise
    assert publisher.published == []
    assert dsql.tables["orchestration_outbox"][0]["published_at"] is None
    assert _logged_event_ids(caplog) == {row.id}


def test_publish_rows_absorbs_unexpected_errors(dsql: Any, publisher: Any) -> None:
    """Any publish error is absorbed (publication is at-least-once)."""
    row = events.write_outbox(
        dsql, events.plan_create_spec(plan_row()), correlation_id=CORR
    )
    publisher.raises = RuntimeError("transport exploded")
    events.publish_rows([row], provider=FakeDSQLProvider(dsql))  # must not raise
    assert dsql.tables["orchestration_outbox"][0]["published_at"] is None


def test_publish_rows_absorbs_marking_failure(dsql: Any, publisher: Any) -> None:
    """A marking failure is best-effort: the published row stays in the
    outbox unpublished and the sweeper republishes (consumers dedupe)."""

    class BrokenProvider:
        def connect(self) -> Any:
            raise RuntimeError("DSQL unavailable")

        def invalidate(self, conn: Any) -> None:  # pragma: no cover
            pass

    row = events.write_outbox(
        dsql, events.plan_create_spec(plan_row()), correlation_id=CORR
    )
    events.publish_rows([row], provider=BrokenProvider())  # must not raise
    assert publisher.published == [row.envelope]
    assert dsql.tables["orchestration_outbox"][0]["published_at"] is None


def test_publish_rows_empty_is_a_no_op(dsql: Any, publisher: Any) -> None:
    """A rejected command reaches publication with zero rows — nothing is
    published (D12: exactly one event per effect, zero for rejections)."""
    events.publish_rows([], provider=FakeDSQLProvider(dsql))
    assert publisher.published == []
