"""AsyncAPI envelope tests for the ten orchestration events (task 8.2; the
three add-four-date-model types were added to the drift list for m-3339).

Every produced message is validated against ``contracts/asyncapi/
orchestration.yaml`` — ``type``, ``source = urn:galaxy:orchestration``,
``subject`` = the affected resource id, ``orderid`` **always** populated,
``correlationid`` populated, ``data.eventId == envelope id`` — plus a drift
test proving the code's EventSpecs and the contract cannot diverge (the
``test_event_hub_envelope_drift.py`` precedent).

Two directions of drift are pinned:

1. **code → contract:** every envelope the ``events.py`` builders produce
   validates against the contract's message payload schema (resolved across
   ``orchestration.yaml`` and the platform ``event-hub.yaml``
   ``TmfEventPayload``), and the set of event types the code produces equals
   the set of message names the contract documents;
2. **contract → code:** the contract's own ``examples`` validate against the
   payload schema, so a contract example that drifts from the delivered
   envelope shape fails here too.

Run with the contract suite (jsonschema_rs ships with schemathesis)::

    uv run --with schemathesis pytest tests/contract -q -k orchestration
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]

# jsonschema_rs ships with schemathesis (the contract suite's dependency);
# the envelope tests validate the AsyncAPI schemas with it.
pytest.importorskip(
    "jsonschema_rs",
    reason="envelope tests need jsonschema_rs: uv run --with schemathesis pytest tests/contract",
)

from jsonschema_rs import Draft202012Validator

# Make the orchestration service source importable (the events.py builders).
sys.path.insert(0, str(ROOT / "services" / "orchestration" / "src"))

from galaxy_common.events import EventSpec, build_envelope
from orchestration import events

ORCHESTRATION_PATH = ROOT / "contracts" / "asyncapi" / "orchestration.yaml"
EVENT_HUB_PATH = ROOT / "contracts" / "asyncapi" / "event-hub.yaml"

COMPONENT = "orchestration"
SOURCE = "urn:galaxy:orchestration"

#: The ten produced event types (the contract's message names) — the seven
#: delivered types plus the three add-four-date-model types (m-3339).
EVENT_TYPES = [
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
]


def _load(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text())


@pytest.fixture(scope="module")
def orchestration_doc() -> dict[str, Any]:
    return _load(ORCHESTRATION_PATH)


@pytest.fixture(scope="module")
def eventhub_doc() -> dict[str, Any]:
    return _load(EVENT_HUB_PATH)


def _resolve_refs(node: Any, orch: dict[str, Any], hub: dict[str, Any]) -> Any:
    """Recursively inline every ``$ref`` in a schema tree.

    ``#/components/schemas/X`` resolves within ``orchestration.yaml``;
    ``./event-hub.yaml#/components/schemas/X`` resolves within the platform
    ``event-hub.yaml`` (the ``TmfEventPayload`` the ``data`` sub-schema
    references). Documentation-only keys are left in place (they carry no
    structural meaning for validation).
    """
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str):
            if ref.startswith("#/"):
                target = _lookup(orch, ref)
            elif ref.startswith("./event-hub.yaml#/"):
                frag = ref.split("#/", 1)[1]
                target = _lookup(hub, "#/" + frag)
            else:  # pragma: no cover — the contracts carry no other ref form
                raise AssertionError(f"unsupported $ref: {ref}")
            # Merge any sibling keys (e.g. `allOf` members) over the target.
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


def _lookup(doc: dict[str, Any], pointer: str) -> Any:
    """Resolve a JSON pointer (``#/components/schemas/X``) in a document."""
    assert pointer.startswith("#/")
    current: Any = doc
    for part in pointer[2:].split("/"):
        current = current[part.replace("~1", "/").replace("~0", "~")]
    return current


def _payload_validator(
    message_name: str, orch: dict[str, Any], hub: dict[str, Any]
) -> Draft202012Validator:
    """A validator for one message's ``payload`` schema with every ``$ref``
    inlined (the on-disk schema keeps the refs; validation needs the tree)."""
    message = orch["components"]["messages"][message_name]
    schema = _resolve_refs(message["payload"], orch, hub)
    return Draft202012Validator(schema)


# ---------------------------------------------------------------------------
# The sample rows each builder consumes (the running example's ids).
# ---------------------------------------------------------------------------

PLAN_ID = "f1e2d3c4-0000-4000-8000-000000000001"
ITEM_ID = "9a8b7c6d-0000-4000-8000-00000000000a"
TASK_ID = "c3d4e5f6-0000-4000-8000-00000000000d"
SERVICE_ORDER_ID = "b1c2d3e4-0000-4000-8000-000000000001"
PRODUCT_ORDER_ID = "a1b2c3d4-0000-4000-8000-000000000001"
CORRELATION_ID = "corr-abc-123"


def _plan_row() -> dict[str, Any]:
    return {
        "id": PLAN_ID,
        "state": "active",
        "service_order_id": SERVICE_ORDER_ID,
        "product_order_id": PRODUCT_ORDER_ID,
        "generation": 1,
    }


def _item_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": ITEM_ID,
        "plan_id": PLAN_ID,
        "product_order_id": PRODUCT_ORDER_ID,
        "state": "completed",
        "attempt": 1,
        "execution_generation": 1,
        "step_id": "activate-security",
        "step_name": "Service live",
        "site_id": "site-a",
        "due_date": "2026-12-31T00:00:00+00:00",
        # add-four-date-model columns (m-3339: the three new builders read them).
        "product_order_item_id": "poi-1",
        "requested_date": "2027-03-31T00:00:00+00:00",
        "committed_date": "2027-02-20T00:00:00+00:00",
        "forecast_date": "2027-02-25T00:00:00+00:00",
        "actual_date": "2027-02-10T12:00:00+00:00",
        "sla_basis_date": "2027-02-20T00:00:00+00:00",
        "sla_basis_source": "committed",
        "derived_status": "complete",
    }
    row.update(overrides)
    return row


def _task_row() -> dict[str, Any]:
    return {
        "id": TASK_ID,
        "failure_reason": "target reported state: rejected after 5 attempts",
        "failure_code": "target-4xx",
        "attempts": 5,
    }


#: The (builder, sample args) for each of the seven produced events.
def _specs() -> list[tuple[str, EventSpec]]:
    return [
        ("OrchestrationPlanCreateEvent", events.plan_create_spec(_plan_row())),
        (
            "OrchestrationPlanStateChangeEvent",
            events.plan_state_change_spec(
                {**_plan_row(), "state": "completed"}, previous_state="active"
            ),
        ),
        (
            "PlanItemStateChangeEvent",
            events.item_state_change_spec(_item_row(), previous_state="waiting"),
        ),
        (
            "PlanItemFalloutEvent",
            events.item_fallout_spec(_item_row(state="fallout"), _task_row()),
        ),
        (
            "PlanJeopardyRaisedEvent",
            events.jeopardy_raised_spec(_item_row(), reason="wait-timeout"),
        ),
        (
            "PlanJeopardyClearedEvent",
            events.jeopardy_cleared_spec(
                _item_row(), reason="completed-within-due-date"
            ),
        ),
        ("PlanMilestoneReachedEvent", events.milestone_reached_spec(_item_row())),
        ("PlanItemDateChangeEvent", events.item_date_change_spec(_item_row())),
        (
            "PlanItemAtRiskRaisedEvent",
            events.item_at_risk_raised_spec(
                _item_row(state="waiting", derived_status="atRisk"),
                reason="forecast-past-basis",
            ),
        ),
        (
            "PlanItemAtRiskClearedEvent",
            events.item_at_risk_cleared_spec(
                _item_row(state="waiting", derived_status="onTrack"),
                reason="committed-date-extended",
            ),
        ),
    ]


# ---------------------------------------------------------------------------
# Every produced message validates against the contract.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("event_type", EVENT_TYPES)
def test_produced_message_validates_against_the_contract(
    event_type: str,
    orchestration_doc: dict[str, Any],
    eventhub_doc: dict[str, Any],
) -> None:
    """The envelope the code produces for ``event_type`` is a valid AsyncAPI
    message payload — and carries the platform envelope invariants:
    ``type``/``source``/``subject``/``orderid``/``correlationid`` and
    ``data.eventId == envelope id``."""
    spec = next(spec for name, spec in _specs() if name == event_type)
    envelope = build_envelope(spec, correlation_id=CORRELATION_ID)

    validator = _payload_validator(event_type, orchestration_doc, eventhub_doc)
    errors = list(validator.iter_errors(envelope))
    assert not errors, f"{event_type} envelope violates the AsyncAPI schema: {errors}"

    # The platform envelope invariants (design › D12 / Events).
    assert envelope["specversion"] == "1.0"
    assert envelope["source"] == SOURCE
    assert envelope["type"] == f"galaxy.{COMPONENT}.{event_type}"
    assert envelope["subject"] == spec.subject
    assert envelope["subject"], "subject must be the affected resource id"
    # orderid is ALWAYS populated (every orchestration event is order-scoped).
    assert envelope["orderid"] == PRODUCT_ORDER_ID
    assert envelope["correlationid"] == CORRELATION_ID
    assert envelope["datacontenttype"] == "application/json"
    # data.eventId == envelope id (one id; consumers dedupe on it).
    assert envelope["id"] == envelope["data"]["eventId"]
    assert envelope["data"]["eventType"] == event_type
    assert envelope["data"]["correlationId"] == CORRELATION_ID


def test_every_contract_message_has_a_code_builder(
    orchestration_doc: dict[str, Any],
) -> None:
    """Drift (code → contract): the set of event types the code produces equals
    the set of message names the contract documents — a new builder without a
    contract message (or vice versa) fails here."""
    produced = {name for name, _ in _specs()}
    documented = set(orchestration_doc["components"]["messages"].keys())
    assert produced == documented, (
        f"the code produces {sorted(produced)} but the contract documents "
        f"{sorted(documented)} — update both together (design › Contracts)"
    )
    assert produced == set(EVENT_TYPES)


def test_contract_message_type_consts_match_the_platform_convention(
    orchestration_doc: dict[str, Any],
) -> None:
    """Drift: each contract message's ``type`` const is
    ``galaxy.orchestration.<messageName>`` and its ``source`` const is
    ``urn:galaxy:orchestration`` — the platform convention the builders emit."""
    for name, message in orchestration_doc["components"]["messages"].items():
        props = message["payload"]["properties"]
        assert props["type"]["const"] == f"galaxy.{COMPONENT}.{name}"
        assert props["source"]["const"] == SOURCE
        # orderid + correlationid are required on every message (order-scoped).
        assert "orderid" in message["payload"]["required"]
        assert "correlationid" in message["payload"]["required"]


@pytest.mark.parametrize("event_type", EVENT_TYPES)
def test_contract_examples_validate_against_the_payload_schema(
    event_type: str,
    orchestration_doc: dict[str, Any],
    eventhub_doc: dict[str, Any],
) -> None:
    """Drift (contract → code): the contract's own ``examples`` validate
    against the payload schema — an example that drifts from the delivered
    envelope shape fails here (and the code-produced envelope above must match
    the same schema)."""
    message = orchestration_doc["components"]["messages"][event_type]
    examples = message["payload"].get("examples") or []
    assert examples, f"{event_type} carries no contract example"
    validator = _payload_validator(event_type, orchestration_doc, eventhub_doc)
    for example in examples:
        payload = example["payload"]
        errors = list(validator.iter_errors(payload))
        assert not errors, (
            f"contract example '{example.get('name')}' for {event_type} violates "
            f"the payload schema: {errors}"
        )


def test_milestone_rule_is_the_single_source_of_the_d13_semantics() -> None:
    """The D13/m-1104 milestone rule lives in one pure function: a named step
    produces exactly one ``PlanMilestoneReachedEvent``; an unnamed step none.
    (The envelope shape is pinned above; this pins the exactly-one rule the
    contract's PlanMilestoneReachedEvent description states.)"""
    named = _item_row(step_name="Service live")
    unnamed = _item_row(step_name=None)
    blank = _item_row(step_name="   ")
    assert len(events.milestone_specs_for_completion(named)) == 1
    assert (
        events.milestone_specs_for_completion(named)[0].event_type
        == "PlanMilestoneReachedEvent"
    )
    assert events.milestone_specs_for_completion(unnamed) == []
    assert events.milestone_specs_for_completion(blank) == []
