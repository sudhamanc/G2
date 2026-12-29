"""Contract tests for the add-appointment-flowback additive surfaces.

Three contract legs the build's group-1 verification (task 1.1) and the test
stage (task 9.2) own, none of which the delivered 1.1.0/1.3.0 example suites
cover because they predate the change:

1. **AsyncAPI** — ``contracts/asyncapi/integration-hub.yaml`` (new): the two
   produced channels carry the boundary-enforced consts
   (``source = urn:galaxy:integration-hub``,
   ``type = galaxy.integration-hub.Appointment{Create,StateChange}Event``),
   the required extensions ``systemid`` / ``externalid`` / ``correlationid``,
   **no** ``orderid``, and the contract's own examples validate against the
   payload schema (resolved across the platform ``event-hub.yaml``). The
   envelopes the hub code actually produces (``build_envelope`` with the
   component extensions) validate against the same schemas — the drift test
   in both directions (the ``test_orchestration_asyncapi.py`` precedent).
2. **OpenAPI integration-hub v1.2.0** — the additive notification ingress
   (``POST /notifications/{systemId}``): the callback-receiver security
   schemes (never a user token), the full response table (200/400/401/404/
   503/500), the ``NotificationResponse`` enum, the widened mapping
   ``direction`` enum and the ``InboundNotificationConfig`` declaration.
3. **OpenAPI project-management v1.4.0** — the additive readOnly source
   attribution on ``Appointment`` and the D8 ``409 StateConflict`` on
   ``patchAppointment``.

The **generated** (Schemathesis) conformance of both bumped OpenAPI contracts
— proving the additive surface breaks no delivered 1.1.0/1.3.0 example — is
the delivered ``test_integration_hub_contract.py`` /
``test_project_management_contract.py`` suites, run unmodified alongside this
module (they drive the whole contract, the new paths included).

Run with the contract suite::

    uv run --with schemathesis pytest tests/contract/test_appointment_flowback_contract.py -q
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]

pytest.importorskip(
    "jsonschema_rs",
    reason="envelope tests need jsonschema_rs: uv run --with schemathesis pytest tests/contract",
)

from jsonschema_rs import Draft202012Validator

# Make the py-common source importable (the envelope builder).
sys.path.insert(0, str(ROOT / "packages" / "py-common" / "src"))

from galaxy_common.events import EventSpec, build_envelope

HUB_ASYNC_PATH = ROOT / "contracts" / "asyncapi" / "integration-hub.yaml"
EVENT_HUB_ASYNC_PATH = ROOT / "contracts" / "asyncapi" / "event-hub.yaml"
HUB_OPENAPI_PATH = ROOT / "contracts" / "openapi" / "integration-hub.yaml"
PM_OPENAPI_PATH = ROOT / "contracts" / "openapi" / "project-management.yaml"

SOURCE = "urn:galaxy:integration-hub"
CREATE_TYPE = "galaxy.integration-hub.AppointmentCreateEvent"
STATE_CHANGE_TYPE = "galaxy.integration-hub.AppointmentStateChangeEvent"


def _load(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text())


@pytest.fixture(scope="module")
def hub_async() -> dict[str, Any]:
    return _load(HUB_ASYNC_PATH)


@pytest.fixture(scope="module")
def event_hub_async() -> dict[str, Any]:
    return _load(EVENT_HUB_ASYNC_PATH)


@pytest.fixture(scope="module")
def hub_openapi() -> dict[str, Any]:
    return _load(HUB_OPENAPI_PATH)


@pytest.fixture(scope="module")
def pm_openapi() -> dict[str, Any]:
    return _load(PM_OPENAPI_PATH)


# ---------------------------------------------------------------------------
# $ref resolution across the two AsyncAPI documents (the orchestration
# precedent): ``./event-hub.yaml#/...`` resolves in the platform contract.
# ---------------------------------------------------------------------------


def _resolve_refs(node: Any, doc: dict[str, Any], platform: dict[str, Any]) -> Any:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str):
            if ref.startswith("#/"):
                target = _lookup(doc, ref)
            elif ref.startswith("./event-hub.yaml#/"):
                target = _lookup(platform, "#/" + ref.split("#/", 1)[1])
            else:  # pragma: no cover
                raise AssertionError(f"unsupported $ref: {ref}")
            resolved = _resolve_refs(target, doc, platform)
            merged = {
                k: _resolve_refs(v, doc, platform)
                for k, v in node.items()
                if k != "$ref"
            }
            if isinstance(resolved, dict) and merged:
                return {**resolved, **merged}
            return resolved
        return {k: _resolve_refs(v, doc, platform) for k, v in node.items()}
    if isinstance(node, list):
        return [_resolve_refs(item, doc, platform) for item in node]
    return node


def _lookup(doc: dict[str, Any], pointer: str) -> Any:
    assert pointer.startswith("#/")
    current: Any = doc
    for part in pointer[2:].split("/"):
        current = current[part.replace("~1", "/").replace("~0", "~")]
    return current


def _payload_validator(
    message_name: str, doc: dict[str, Any], platform: dict[str, Any]
) -> Draft202012Validator:
    message = doc["components"]["messages"][message_name]
    schema = _resolve_refs(message["payload"], doc, platform)
    return Draft202012Validator(schema)


# ---------------------------------------------------------------------------
# 1. AsyncAPI — structure, consts, extensions, no orderid
# ---------------------------------------------------------------------------


def test_asyncapi_declares_the_two_produced_channels(hub_async: dict[str, Any]) -> None:
    channels = hub_async["channels"]
    assert set(channels) == {
        "appointmentNotificationCreate",
        "appointmentNotificationStateChange",
    }
    create = channels["appointmentNotificationCreate"]["messages"][
        "AppointmentCreateEvent"
    ]
    state = channels["appointmentNotificationStateChange"]["messages"][
        "AppointmentStateChangeEvent"
    ]
    assert create["$ref"].endswith("/AppointmentCreateEvent")
    assert state["$ref"].endswith("/AppointmentStateChangeEvent")
    # Both operations are sends (the hub produces; it consumes nothing here).
    ops = hub_async["operations"]
    assert ops["publishAppointmentCreate"]["action"] == "send"
    assert ops["publishAppointmentStateChange"]["action"] == "send"


@pytest.mark.parametrize(
    ("message_name", "event_type"),
    [
        ("AppointmentCreateEvent", CREATE_TYPE),
        ("AppointmentStateChangeEvent", STATE_CHANGE_TYPE),
    ],
)
def test_asyncapi_payload_consts_and_required_extensions(
    message_name: str,
    event_type: str,
    hub_async: dict[str, Any],
    event_hub_async: dict[str, Any],
) -> None:
    """The boundary-enforced consts (D3) and the required extensions; no
    orderid anywhere in the payload schema."""
    message = hub_async["components"]["messages"][message_name]
    payload = message["payload"]
    assert payload["properties"]["source"]["const"] == SOURCE
    assert payload["properties"]["type"]["const"] == event_type
    assert payload["properties"]["specversion"]["const"] == "1.0"
    assert payload["properties"]["datacontenttype"]["const"] == "application/json"
    required = set(payload["required"])
    assert {"systemid", "externalid", "correlationid"} <= required
    # No orderid — the event names carry no Order (the boundary's rule 4).
    assert "orderid" not in required
    assert "orderid" not in payload["properties"]
    # The schema text itself never mentions orderid as a field.
    assert "orderid" not in yaml.dump(payload)


@pytest.mark.parametrize(
    "message_name",
    ["AppointmentCreateEvent", "AppointmentStateChangeEvent"],
)
def test_asyncapi_examples_validate_against_the_payload_schema(
    message_name: str, hub_async: dict[str, Any], event_hub_async: dict[str, Any]
) -> None:
    """Contract → code drift: the contract's own examples validate (a
    contract example that drifts from the delivered envelope shape fails
    here)."""
    validator = _payload_validator(message_name, hub_async, event_hub_async)
    # The examples live inside the message's payload schema (the AsyncAPI 3
    # ``payload.examples`` form this contract uses).
    examples = hub_async["components"]["messages"][message_name]["payload"].get(
        "examples", []
    )
    assert examples, "the contract documents no example for this message"
    for example in examples:
        errors = list(validator.iter_errors(example["payload"]))
        assert not errors, (
            f"{message_name} example '{example.get('name')}' invalid: {errors[:3]}"
        )


def test_code_envelopes_validate_against_the_asyncapi_schemas(
    hub_async: dict[str, Any], event_hub_async: dict[str, Any]
) -> None:
    """Code → contract drift: the envelope the hub's notifications route
    produces (``build_envelope`` with the component extensions, no order id)
    validates against both message payload schemas."""
    create_validator = _payload_validator(
        "AppointmentCreateEvent", hub_async, event_hub_async
    )
    state_validator = _payload_validator(
        "AppointmentStateChangeEvent", hub_async, event_hub_async
    )

    for message_name, event_type, validator in (
        ("AppointmentCreateEvent", CREATE_TYPE, create_validator),
        ("AppointmentStateChangeEvent", STATE_CHANGE_TYPE, state_validator),
    ):
        spec = EventSpec(  # type: ignore[arg-type]
            component="integration-hub",
            event_type=event_type.rsplit(".", 1)[-1],
            subject="ext-appt-1",
            event={
                "appointment": {
                    "externalRef": "ext-appt-1",
                    "category": "siteSurvey",
                    "validFor": {
                        "start": "2027-02-10T09:00:00Z",
                        "end": "2027-02-10T11:00:00Z",
                    },
                },
                "projectRef": "proj-1",
                "siteRef": "site-a",
                "notificationId": "notif-1",
            },
            order_id=None,
        )
        envelope = build_envelope(
            spec,
            correlation_id="corr-notif-9001",
            extensions={"systemid": "ext-sched", "externalid": "ext-appt-1"},
        )
        errors = list(validator.iter_errors(envelope))
        assert not errors, f"{message_name} code envelope invalid: {errors[:3]}"
        assert envelope["source"] == SOURCE
        assert envelope["type"] == event_type
        assert "orderid" not in envelope


# ---------------------------------------------------------------------------
# 2. OpenAPI integration-hub v1.2.0 — the additive notification ingress
# ---------------------------------------------------------------------------


def test_hub_contract_version_and_notification_route(
    hub_openapi: dict[str, Any],
) -> None:
    assert hub_openapi["info"]["version"] == "1.3.0"
    path = hub_openapi["paths"]["/notifications/{systemId}"]
    post = path["post"]
    assert post["operationId"] == "receiveNotification"
    # The callback-receiver security schemes — never a user/management token.
    schemes = {frozenset(scheme) for scheme in post["security"]}
    assert frozenset({"callbackSignature", "callbackTimestamp"}) in schemes
    assert frozenset({"callbackOAuth"}) in schemes
    for scheme in schemes:
        assert not any(
            "user" in name.lower() or "jwt" in name.lower() for name in scheme
        )


def test_hub_notification_response_table(hub_openapi: dict[str, Any]) -> None:
    """The design's response table: 200/400/401/404/503/500, TMF Error on
    every failure, NotificationResponse on 200."""
    responses = hub_openapi["paths"]["/notifications/{systemId}"]["post"]["responses"]
    assert set(responses) == {"200", "400", "401", "404", "503", "500"}
    # 200 → NotificationResponse with the accepted/duplicate enum.
    content_200 = responses["200"]["content"]["application/json"]
    assert content_200["schema"]["$ref"].endswith("/NotificationResponse")
    notification_response = hub_openapi["components"]["schemas"]["NotificationResponse"]
    assert notification_response["properties"]["result"]["enum"] == [
        "accepted",
        "duplicate",
    ]
    # Every failure response is a TMF Error (500 rides the shared
    # InternalError response component — resolved here).
    for status in ("400", "401", "404", "503", "500"):
        response = responses[status]
        if "$ref" in response:  # the 500 leg
            response = hub_openapi["components"]["responses"][
                response["$ref"].rsplit("/", 1)[-1]
            ]
        content = response["content"]["application/json"]
        assert content["schema"]["$ref"].endswith("/Error"), status


def test_hub_mapping_direction_widened_and_inbound_declaration(
    hub_openapi: dict[str, Any],
) -> None:
    schemas = hub_openapi["components"]["schemas"]
    # The mapping direction enum includes notification (the CHECK extension).
    mapping = schemas["Mapping"]
    assert "notification" in mapping["properties"]["direction"]["enum"]
    # The inbound declaration schema exists and requires the mapping ref.
    inbound = schemas["InboundNotificationConfig"]
    assert "notification" in inbound["properties"]
    notification_cfg = inbound["properties"]["notification"]
    assert "mapping" in notification_cfg["properties"]
    # The registry example carries the ext-sched inbound declaration.
    example = json.dumps(hub_openapi)
    assert "ext-sched/appointment-notification" in example


# ---------------------------------------------------------------------------
# 3. OpenAPI project-management v1.4.0 — the additive read fields + D8 409
# ---------------------------------------------------------------------------


def test_pm_contract_version_and_readonly_source_fields(
    pm_openapi: dict[str, Any],
) -> None:
    assert pm_openapi["info"]["version"] == "1.5.0"
    appointment = pm_openapi["components"]["schemas"]["Appointment"]
    for field in ("source", "sourceSystemId", "sourceExternalRef"):
        assert field in appointment["properties"], field
        assert appointment["properties"][field].get("readOnly") is True, field
    # The fields are additive — not in the required list.
    assert not (
        {"source", "sourceSystemId", "sourceExternalRef"}
        & set(appointment.get("required", []))
    )


def test_pm_patch_appointment_declares_the_d8_409(pm_openapi: dict[str, Any]) -> None:
    """The D8 native-mutation refusal is in the contract: patchAppointment
    answers 409 for an externally sourced record (design D8 / Handlers › 4)."""
    patch = pm_openapi["paths"]["/tmf-api/projectManagement/v5/appointment/{id}"][
        "patch"
    ]
    assert patch["operationId"] == "patchAppointment"
    assert "409" in patch["responses"]
    description = (
        patch["responses"]["409"].get("description", "") + patch["description"]
    )
    assert "external" in description.lower()
