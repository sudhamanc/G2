"""DSL and event contract tests (task 7.2 of add-service-catalog).

Two contract-sync rules, proven mechanically:

1. **The DSL library covers the OpenAPI step contract.** The normative JSON
   Schema of the DSL is the ``Step``/``FulfillmentPattern`` component set in
   ``contracts/openapi/service-catalog.yaml`` (design › Versioning). This
   module asserts ``galaxy_fulfillment_dsl``'s ``model_json_schema()`` is a
   **superset** of the contract's ``Step``/``FulfillmentPattern`` required and
   enum sets — every step kind the contract discriminates on exists in the
   model, every contract-required field of every kind is required (or at
   least present) in the model, and every contract enum value is accepted.

2. **The published envelopes validate against the AsyncAPI contract.** Every
   envelope ``service_catalog.events`` builds (the three state-change types)
   validates against the message payload schemas of
   ``contracts/asyncapi/service-catalog.yaml`` (with the platform
   ``TmfEventPayload`` resolved from ``contracts/asyncapi/event-hub.yaml``),
   and carries the documented envelope invariants (``source``, ``type``,
   ``subject``, ``correlationid``, **no** ``orderid``, ``data.eventId`` ==
   ``id``).

Each rule has a **mutation check**: the comparison is factored into a helper,
and the mutation test feeds it a deliberately broken input (a dropped step
kind, a dropped required field, a dropped envelope field) and asserts the
helper rejects it — so the tests fail when a step kind or envelope field is
dropped, which is the point of a drift test.

Run with the contract suite (jsonschema_rs ships with schemathesis)::

    uv run --with schemathesis pytest tests/contract/test_service_catalog_dsl_contract.py -q
"""

from __future__ import annotations

import copy
import uuid
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]

# jsonschema_rs ships with schemathesis (the contract suite's dependency);
# the envelope validation uses it.
pytest.importorskip(
    "jsonschema_rs",
    reason="drift test needs jsonschema_rs: uv run --with schemathesis pytest tests/contract",
)

from galaxy_common.events import build_envelope
from galaxy_fulfillment_dsl.models import (
    STEP_KINDS,
    FulfillmentPattern,
)
from jsonschema_rs import Draft202012Validator
from service_catalog import events as sc_events

OPENAPI_PATH = ROOT / "contracts" / "openapi" / "service-catalog.yaml"
ASYNCAPI_PATH = ROOT / "contracts" / "asyncapi" / "service-catalog.yaml"
EVENT_HUB_ASYNC_PATH = ROOT / "contracts" / "asyncapi" / "event-hub.yaml"


def _load(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text())


@pytest.fixture(scope="module")
def openapi_doc() -> dict[str, Any]:
    return _load(OPENAPI_PATH)


@pytest.fixture(scope="module")
def asyncapi_doc() -> dict[str, Any]:
    return _load(ASYNCAPI_PATH)


# ===========================================================================
# 1. The DSL model schema covers the OpenAPI Step/FulfillmentPattern contract
# ===========================================================================

#: OpenAPI step branches keyed by kind (the discriminator mapping).
_KIND_BRANCHES = {
    "callSystem": "CallSystemStep",
    "waitForEvent": "WaitForEventStep",
    "fanOut": "FanOutStep",
    "manualTask": "ManualTaskStep",
    "approval": "ApprovalStep",
    "timer": "TimerStep",
    "compensation": "CompensationStep",
}


def _openapi_step_branches(openapi_doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """``{kind: merged-branch-schema}`` — the ``allOf`` composition resolved."""
    schemas = openapi_doc["components"]["schemas"]
    step = schemas["Step"]
    mapping = step["discriminator"]["mapping"]
    branches: dict[str, dict[str, Any]] = {}
    for kind, ref in mapping.items():
        name = ref.rsplit("/", 1)[-1]
        branch = schemas[name]
        merged: dict[str, Any] = {"required": [], "properties": {}}
        for part in branch["allOf"]:
            if "$ref" in part:
                part = schemas[part["$ref"].rsplit("/", 1)[-1]]
            merged["required"].extend(part.get("required", []))
            merged["properties"].update(part.get("properties", {}))
        branches[kind] = merged
    return branches


def _model_step_defs() -> dict[str, dict[str, Any]]:
    """The ``$defs`` of ``FulfillmentPattern.model_json_schema()``."""
    schema = FulfillmentPattern.model_json_schema()
    return dict(schema.get("$defs", {}))


def _property_enum(prop_schema: dict[str, Any]) -> set[Any] | None:
    """The ``enum`` of a property schema, resolving the nullable ``anyOf``
    form (``string|enum`` or ``null``) Pydantic emits for an optional enum
    field (e.g. ``CallSystemStep.completionMode`` now nullable for the
    capability-target form — add-capability-registry)."""
    if "enum" in prop_schema:
        return set(prop_schema["enum"])
    for branch in prop_schema.get("anyOf", []):
        if isinstance(branch, dict) and "enum" in branch:
            return set(branch["enum"])
    return None


def _property_pattern(prop_schema: dict[str, Any]) -> str | None:
    """The ``pattern`` of a property schema, resolving the nullable ``anyOf``
    form for an optional string field."""
    if "pattern" in prop_schema:
        return str(prop_schema["pattern"])
    for branch in prop_schema.get("anyOf", []):
        if isinstance(branch, dict) and "pattern" in branch:
            return str(branch["pattern"])
    return None


def _model_required_and_enums(
    defs: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """``{model-name: {required: set, enums: {prop: set(values)}}}``."""
    out: dict[str, dict[str, Any]] = {}
    for name, definition in defs.items():
        if definition.get("type") != "object":
            continue
        required = set(definition.get("required", []))
        enums: dict[str, set[Any]] = {}
        for prop, prop_schema in definition.get("properties", {}).items():
            values = _property_enum(prop_schema)
            if values is not None:
                enums[prop] = values
        out[name] = {
            "required": required,
            "enums": enums,
            "properties": set(definition.get("properties", {})),
        }
    return out


def _check_dsl_covers_openapi(
    openapi_doc: dict[str, Any],
    model_defs: dict[str, dict[str, Any]],
) -> None:
    """The superset assertion, factored out so the mutation tests can feed it
    a broken ``model_defs`` and prove the check actually fails."""
    branches = _openapi_step_branches(openapi_doc)
    models = _model_required_and_enums(model_defs)

    # (a) Every contract step kind has a model, and the kind sets are equal.
    assert set(branches) == set(STEP_KINDS), (
        f"step kinds drifted: contract {sorted(branches)} vs model {sorted(STEP_KINDS)}"
    )
    for kind, branch_name in _KIND_BRANCHES.items():
        assert branch_name in models, f"the model has no {branch_name}"

    # (b) Every contract-required field of every kind is present in the model
    #     (required in the model, or an accepted optional).
    for kind, branch in branches.items():
        model = models[_KIND_BRANCHES[kind]]
        missing = set(branch["required"]) - model["properties"]
        assert not missing, (
            f"{_KIND_BRANCHES[kind]} is missing contract-required fields {sorted(missing)}"
        )
        # The common StepBase fields are required in both.
        for field in ("id", "kind", "retryPolicy", "timeout"):
            assert field in branch["required"], f"contract lost StepBase.{field}"
            assert field in model["required"], (
                f"{_KIND_BRANCHES[kind]} no longer requires {field}"
            )

    # (c) Every contract enum value is accepted by the model.
    for kind, branch in branches.items():
        model = models[_KIND_BRANCHES[kind]]
        for prop, prop_schema in branch["properties"].items():
            if "enum" not in prop_schema:
                continue
            contract_values = set(prop_schema["enum"])
            model_values = model["enums"].get(prop)
            assert model_values is not None, (
                f"{_KIND_BRANCHES[kind]}.{prop} lost its enum in the model"
            )
            assert contract_values <= model_values, (
                f"{_KIND_BRANCHES[kind]}.{prop}: the model dropped contract values "
                f"{sorted(contract_values - model_values)}"
            )

    # (d) The retry policy and the dslVersion enum match the contract.
    retry = openapi_doc["components"]["schemas"]["RetryPolicy"]
    assert "RetryPolicy" in models, "the model has no RetryPolicy"
    assert set(retry["required"]) <= models["RetryPolicy"]["required"], (
        "RetryPolicy required fields drifted"
    )
    pattern_schema = openapi_doc["components"]["schemas"]["FulfillmentPattern"]
    dsl_enum = set(pattern_schema["properties"]["dslVersion"]["enum"])
    assert dsl_enum == {"1.0"}
    assert FulfillmentPattern.model_fields["dslVersion"].annotation is not None

    # (e) The additive capability-target form is present in both the contract
    #     and the model (add-capability-registry, ADR-0036): the contract
    #     ``CallSystemStep`` declares ``capability`` with the pinned name
    #     pattern and the model accepts it with the same pattern; the
    #     contract's ``PlanPreviewItem`` carries ``capability`` so a dry run
    #     can report an unresolved target.
    call_branch = branches["callSystem"]
    assert "capability" in call_branch["properties"], (
        "contract CallSystemStep lost the capability-target field"
    )
    contract_pattern = _property_pattern(call_branch["properties"]["capability"])
    assert contract_pattern == r"^[a-z][A-Za-z0-9]{0,63}$", (
        f"contract CallSystemStep.capability pattern drifted: {contract_pattern!r}"
    )
    assert "capability" in models["CallSystemStep"]["properties"], (
        "model CallSystemStep no longer accepts the capability-target field"
    )
    preview = openapi_doc["components"]["schemas"]["PlanPreviewItem"]
    assert "capability" in preview["properties"], (
        "contract PlanPreviewItem lost the capability preview attribute"
    )
    assert _property_pattern(preview["properties"]["capability"]) == contract_pattern


def test_dsl_model_schema_covers_the_openapi_step_contract(
    openapi_doc: dict[str, Any],
) -> None:
    """``galaxy_fulfillment_dsl``'s model schema is a superset of the contract's
    ``Step``/``FulfillmentPattern`` required and enum sets: every step kind,
    every kind-specific required field and every enum value the contract
    discriminates on exists in the model (req: fulfillment-patterns › Step
    kinds carry the fields their kind requires)."""
    _check_dsl_covers_openapi(openapi_doc, _model_step_defs())


def test_mutation_dropping_a_step_kind_breaks_the_dsl_contract_check(
    openapi_doc: dict[str, Any],
) -> None:
    """Mutation check: if a step kind is dropped from the model, the coverage
    check must fail (the contract still discriminates on it)."""
    defs = _model_step_defs()
    mutated = copy.deepcopy(defs)
    del mutated["TimerStep"]  # the contract still has a timer step
    with pytest.raises(AssertionError):
        _check_dsl_covers_openapi(openapi_doc, mutated)


def test_mutation_dropping_a_required_field_breaks_the_dsl_contract_check(
    openapi_doc: dict[str, Any],
) -> None:
    """Mutation check: if a still-contract-required field is dropped from the
    model, the coverage check must fail.

    The capability-target form made the delivered system-only fields optional
    on ``CallSystemStep`` (the contract now requires only ``kind`` plus the
    ``StepBase`` fields), so the mutation drops ``kind`` — still `required` on
    every contract step branch."""
    defs = _model_step_defs()
    mutated = copy.deepcopy(defs)
    mutated["CallSystemStep"]["required"] = [
        f for f in mutated["CallSystemStep"].get("required", []) if f != "kind"
    ]
    mutated["CallSystemStep"]["properties"].pop("kind", None)
    with pytest.raises(AssertionError):
        _check_dsl_covers_openapi(openapi_doc, mutated)


def test_mutation_dropping_the_capability_field_breaks_the_dsl_contract_check(
    openapi_doc: dict[str, Any],
) -> None:
    """Mutation check: dropping the capability-target field from the model
    (or the contract) must fail the coverage check — the additive form is
    pinned in lock-step (fulfillment-patterns › CallSystem steps accept a
    capability target form)."""
    defs = _model_step_defs()
    mutated = copy.deepcopy(defs)
    mutated["CallSystemStep"]["properties"].pop("capability", None)
    with pytest.raises(AssertionError):
        _check_dsl_covers_openapi(openapi_doc, mutated)

    contract_mutated = copy.deepcopy(openapi_doc)
    contract_mutated["components"]["schemas"]["CallSystemStep"]["allOf"][1][
        "properties"
    ].pop("capability", None)
    with pytest.raises(AssertionError):
        _check_dsl_covers_openapi(contract_mutated, _model_step_defs())

    contract_preview_mutated = copy.deepcopy(openapi_doc)
    contract_preview_mutated["components"]["schemas"]["PlanPreviewItem"][
        "properties"
    ].pop("capability", None)
    with pytest.raises(AssertionError):
        _check_dsl_covers_openapi(contract_preview_mutated, _model_step_defs())


def test_capability_target_preview_carries_capability_and_no_adapter_fields(
    openapi_doc: dict[str, Any],
) -> None:
    """Contract-shaped assertion for the preview surface: a dry run of a
    capability-target ``callSystem`` step emits a ``PlanPreviewItem`` carrying
    ``capability`` and no adapter/routing/system/operation/completionMode
    attributes (fulfillment-patterns › Dry run previews capability-target
    steps unresolved)."""
    from galaxy_fulfillment_dsl.expand import Sample, expand

    retry = {
        "maxAttempts": 3,
        "initialInterval": "PT30S",
        "backoffCoefficient": 2.0,
        "maxInterval": "PT15M",
    }
    document = {
        "dslVersion": "1.0",
        "steps": [
            {
                "id": "activate",
                "kind": "callSystem",
                "capability": "activateService",
                "dependsOn": [],
                "retryPolicy": retry,
                "timeout": "P10D",
                "jeopardyAfter": "P7D",
                "ponr": True,
            }
        ],
    }
    preview = expand(document, Sample.of(["site-a"]))
    item = preview.items[0].to_dict()
    assert item["capability"] == "activateService"
    for absent in (
        "adapterId",
        "routingRuleId",
        "systemId",
        "system",
        "operation",
        "completionMode",
        "pollInterval",
    ):
        assert absent not in item, f"preview must not resolve {absent}"
    # The contract's PlanPreviewItem declares the capability attribute.
    assert (
        "capability"
        in openapi_doc["components"]["schemas"]["PlanPreviewItem"]["properties"]
    )


def test_explicit_null_target_fields_are_rejected_by_the_dsl_validator() -> None:
    """CR-M1 contract pin: explicit JSON ``null`` on any ``callSystem`` target
    field is rejected in phase 1 naming the step and field (message includes
    ``null``) — a null target never passes validation and never canonicalizes
    into a target-less step (fulfillment-patterns › CallSystem target forms are
    mutually exclusive; › Step kinds carry the fields their kind requires).

    Omitted target fields keep the delivered phase-3 rules: neither form is
    ``MissingField`` and a capability alongside a system-target field is
    ``ConflictingTarget``; a valid capability or system target stays accepted.
    """
    from galaxy_fulfillment_dsl.validate import validate

    retry = {
        "maxAttempts": 1,
        "initialInterval": "PT1S",
        "backoffCoefficient": 1,
        "maxInterval": "PT1S",
    }
    base = {
        "id": "activate",
        "kind": "callSystem",
        "retryPolicy": retry,
        "timeout": "P10D",
    }

    def _doc(step: dict[str, Any]) -> dict[str, Any]:
        return {"dslVersion": "1.0", "steps": [step]}

    # capability: null alone — rejected naming step activate and field capability.
    issues = validate(_doc({**base, "capability": None}), lambda _s: True)
    assert issues, "capability: null must not pass validation"
    assert issues[0].code == "InvalidStep"
    assert issues[0].step_id == "activate"
    assert issues[0].field == "capability"
    assert "null" in issues[0].message.lower()

    # Explicit null on each system-target field — all rejected naming the field.
    for field in ("system", "operation", "completionMode", "pollInterval"):
        step = {
            **base,
            "system": "oso",
            "operation": "createDesign",
            "completionMode": "callback",
            field: None,
        }
        issues = validate(_doc(step), lambda _s: True)
        # system/operation/completionMode null alone still fail phase 1; for
        # pollInterval the valid system target plus explicit null fails phase 1.
        assert any(
            issue.code == "InvalidStep"
            and issue.step_id == "activate"
            and issue.field == field
            and "null" in issue.message.lower()
            for issue in issues
        ), f"{field}: null was not rejected naming the field: {issues}"

    # All-null system target fields — each field named, never accepted.
    all_null = {**base, "system": None, "operation": None, "completionMode": None}
    issues = validate(_doc(all_null), lambda _s: True)
    fields_rejected = {
        issue.field
        for issue in issues
        if issue.code == "InvalidStep" and "null" in issue.message.lower()
    }
    assert {"system", "operation", "completionMode"} <= fields_rejected

    # capability: null alongside a valid system target — null wins (InvalidStep
    # naming capability), never the ConflictingTarget misclassification.
    mixed = {
        **base,
        "capability": None,
        "system": "oso",
        "operation": "createDesign",
        "completionMode": "callback",
    }
    issues = validate(_doc(mixed), lambda _s: True)
    assert any(
        issue.code == "InvalidStep"
        and issue.field == "capability"
        and "null" in issue.message.lower()
        for issue in issues
    )
    assert all(issue.code != "ConflictingTarget" for issue in issues)

    # Delivered omitted-field rules still hold, and valid target forms pass.
    neither = validate(_doc(base), lambda _s: True)
    assert {issue.field for issue in neither if issue.code == "MissingField"} == {
        "system",
        "operation",
        "completionMode",
    }
    assert (
        validate(_doc({**base, "capability": "activateService"}), lambda _s: True) == []
    )
    assert (
        validate(
            _doc(
                {
                    **base,
                    "system": "oso",
                    "operation": "createDesign",
                    "completionMode": "callback",
                }
            ),
            lambda _s: True,
        )
        == []
    )


def test_mutation_dropping_an_enum_value_breaks_the_dsl_contract_check(
    openapi_doc: dict[str, Any],
) -> None:
    """Mutation check: if the model drops an enum value the contract allows
    (e.g. the ``poll`` completion mode), the coverage check must fail."""
    defs = _model_step_defs()
    mutated = copy.deepcopy(defs)
    call = mutated["CallSystemStep"]
    call["properties"]["completionMode"]["enum"] = ["sync", "callback"]  # no poll
    with pytest.raises(AssertionError):
        _check_dsl_covers_openapi(openapi_doc, mutated)


# ===========================================================================
# 2. The published envelopes validate against the AsyncAPI contract
# ===========================================================================


def _asyncapi_validator(
    asyncapi_doc: dict[str, Any], event_hub_doc: dict[str, Any], message: str
):
    """A validator for one AsyncAPI message payload with its ``$ref``s resolved
    (the platform ``TmfEventPayload`` from event-hub.yaml and the concrete
    ``<Resource>StateChange`` body from the same document)."""
    payload = copy.deepcopy(asyncapi_doc["components"]["messages"][message]["payload"])
    schemas = asyncapi_doc["components"]["schemas"]
    all_of = payload["properties"]["data"]["allOf"]
    resolved = []
    for part in all_of:
        if "$ref" in part:
            ref = part["$ref"]
            if ref.startswith("./event-hub.yaml"):
                resolved.append(
                    copy.deepcopy(
                        event_hub_doc["components"]["schemas"]["TmfEventPayload"]
                    )
                )
            else:
                resolved.append(copy.deepcopy(schemas[ref.rsplit("/", 1)[-1]]))
        else:
            # The concrete ``event`` body is a nested local $ref; resolve it too.
            event_ref = part.get("properties", {}).get("event", {}).get("$ref")
            if event_ref:
                part = copy.deepcopy(part)
                part["properties"]["event"] = copy.deepcopy(
                    schemas[event_ref.rsplit("/", 1)[-1]]
                )
            resolved.append(part)
    payload["properties"]["data"] = {"allOf": resolved}
    return Draft202012Validator(payload)


def _spec_doc(spec_id: str = "5a1c2d3e-0000-4000-8000-000000000001") -> dict[str, Any]:
    """A repository-shaped service specification doc (the sink's input)."""
    return {
        "id": spec_id,
        "name": "Managed SD-WAN Site",
        "version_number": 1,
        "family_name": "Managed SD-WAN Site",
        "service_role": "CFS",
        "lifecycle_status": "active",
    }


def _rule_doc(rule_id: str = "8c1c2d3e-0000-4000-8000-000000000001") -> dict[str, Any]:
    return {
        "id": rule_id,
        "product_spec_id": "6b1c2d3e-0000-4000-8000-000000000001",
        "version_number": 1,
        "lifecycle_status": "active",
    }


def _pattern_doc(
    pattern_id: str = "7f1c2d3e-0000-4000-8000-000000000001",
) -> dict[str, Any]:
    return {
        "id": pattern_id,
        "spec_id": "5a1c2d3e-0000-4000-8000-000000000001",
        "version_number": 1,
        "lifecycle_status": "published",
    }


def _archetype_doc(archetype_id: str = "a1c2d3e4-0000-4000-8000-000000000001") -> dict[str, Any]:
    """A repository-shaped archetype definition row (the registry event sink)."""
    return {
        "id": archetype_id,
        "code": "managed-hardware-service",
        "name": "Managed Hardware + Service",
        "status": "active",
    }


def _modifier_doc(modifier_id: str = "8d4e5f6a-0000-4000-8000-000000000001") -> dict[str, Any]:
    """A repository-shaped modifier definition row."""
    return {
        "id": modifier_id,
        "code": "delivery",
        "name": "Delivery",
        "status": "active",
    }


_EVENT_BUILDERS = {
    "ServiceSpecificationStateChangeEvent": lambda: sc_events.spec_event(_spec_doc()),
    "DecompositionRuleStateChangeEvent": lambda: sc_events.rule_event(_rule_doc()),
    "FulfillmentPatternStateChangeEvent": lambda: sc_events.pattern_event(_pattern_doc()),
    "ArchetypeStateChangeEvent": lambda: sc_events.archetype_event(_archetype_doc()),
    "ModifierStateChangeEvent": lambda: sc_events.modifier_event(_modifier_doc()),
}


@pytest.mark.parametrize("event_type", sorted(_EVENT_BUILDERS))
def test_published_envelope_validates_against_the_asyncapi_contract(
    event_type: str,
    asyncapi_doc: dict[str, Any],
) -> None:
    """Every envelope ``service_catalog.events`` builds validates against the
    AsyncAPI message payload schema and carries the documented invariants
    (req: service-catalog › Catalog changes are published as events;
    fulfillment-patterns › Pattern changes are published as events)."""
    event_hub_doc = _load(EVENT_HUB_ASYNC_PATH)
    spec = _EVENT_BUILDERS[event_type]()
    assert spec.component == "service-catalog"
    assert spec.order_id is None, "no event name contains Order"
    envelope = build_envelope(spec, correlation_id="corr-1")

    validator = _asyncapi_validator(asyncapi_doc, event_hub_doc, event_type)
    errors = list(validator.iter_errors(envelope))
    assert not errors, f"{event_type} violates the AsyncAPI schema: {errors}"

    # The documented envelope invariants.
    assert envelope["specversion"] == "1.0"
    assert envelope["source"] == "urn:galaxy:service-catalog"
    assert envelope["type"] == f"galaxy.service-catalog.{event_type}"
    assert envelope["subject"] == spec.subject
    assert envelope["datacontenttype"] == "application/json"
    assert envelope["correlationid"] == "corr-1"
    assert "orderid" not in envelope
    assert envelope["data"]["eventId"] == envelope["id"]
    assert envelope["data"]["correlationId"] == "corr-1"
    assert envelope["data"]["eventType"] == event_type


def test_mutation_dropping_an_envelope_field_breaks_validation(
    asyncapi_doc: dict[str, Any],
) -> None:
    """Mutation check: an envelope missing a required field (``correlationid``)
    must fail AsyncAPI validation — the drift test detects a dropped field."""
    event_hub_doc = _load(EVENT_HUB_ASYNC_PATH)
    spec = sc_events.spec_event(_spec_doc())
    envelope = build_envelope(spec, correlation_id="corr-1")
    mutated = copy.deepcopy(envelope)
    del mutated["correlationid"]
    validator = _asyncapi_validator(
        asyncapi_doc, event_hub_doc, "ServiceSpecificationStateChangeEvent"
    )
    errors = list(validator.iter_errors(mutated))
    assert errors, "the AsyncAPI schema no longer requires correlationid"


def test_mutation_wrong_source_breaks_validation(asyncapi_doc: dict[str, Any]) -> None:
    """Mutation check: an envelope from the wrong component (spoofed source)
    must fail the ``const`` on ``source``."""
    event_hub_doc = _load(EVENT_HUB_ASYNC_PATH)
    spec = sc_events.spec_event(_spec_doc())
    envelope = build_envelope(spec, correlation_id="corr-1")
    mutated = copy.deepcopy(envelope)
    mutated["source"] = "urn:galaxy:product-catalog"
    validator = _asyncapi_validator(
        asyncapi_doc, event_hub_doc, "ServiceSpecificationStateChangeEvent"
    )
    errors = list(validator.iter_errors(mutated))
    assert errors, "the AsyncAPI schema no longer pins the source"


def test_event_specs_are_order_free_and_subject_is_the_version_id() -> None:
    """The EventSpec builders carry ``order_id=None`` (no ``orderid``
    extension) and the resource id as subject."""
    for builder in _EVENT_BUILDERS.values():
        spec = builder()
        assert spec.order_id is None
        assert spec.subject
        uuid.UUID(spec.subject)  # the subject is a definition or version id


_REGISTRY_EVENT_CASES = {
    "ArchetypeStateChangeEvent": (_archetype_doc(), "archetype", sc_events.archetype_event),
    "ModifierStateChangeEvent": (_modifier_doc(), "modifier", sc_events.modifier_event),
}


@pytest.mark.parametrize("event_type", sorted(_REGISTRY_EVENT_CASES))
def test_registry_event_payload_names_only_identity_code_name_and_status(
    event_type: str,
    asyncapi_doc: dict[str, Any],
) -> None:
    """The registry event payload carries only ``id``, ``code``, the optional
    ``name`` and ``status`` (req: service-catalog › Registry changes are
    published as events; design › Events and interfaces)."""
    doc, key, builder = _REGISTRY_EVENT_CASES[event_type]
    spec = builder(doc)
    envelope = build_envelope(spec, correlation_id="corr-7")
    payload = envelope["data"]["event"][key]
    assert set(payload) <= {"id", "code", "name", "status"}
    assert payload["id"] == doc["id"]
    assert payload["code"] == doc["code"]
    assert payload["name"] == doc["name"]
    assert payload["status"] == "active"
    assert envelope["subject"] == doc["id"], "subject is the definition id"
    assert envelope["type"] == f"galaxy.service-catalog.{event_type}"

    event_hub_doc = _load(EVENT_HUB_ASYNC_PATH)
    validator = _asyncapi_validator(asyncapi_doc, event_hub_doc, event_type)
    assert not list(validator.iter_errors(envelope))


@pytest.mark.parametrize("event_type", sorted(_REGISTRY_EVENT_CASES))
def test_registry_event_name_is_optional_and_omitted_when_absent(
    event_type: str,
    asyncapi_doc: dict[str, Any],
) -> None:
    """``name`` is optional in the payload: absent when the definition has
    none, and the envelope still validates."""
    doc, key, builder = _REGISTRY_EVENT_CASES[event_type]
    without_name = {**doc, "name": None}
    envelope = build_envelope(builder(without_name), correlation_id="corr-8")
    payload = envelope["data"]["event"][key]
    assert "name" not in payload
    assert payload["status"] == "active"
    assert "orderid" not in envelope
    event_hub_doc = _load(EVENT_HUB_ASYNC_PATH)
    validator = _asyncapi_validator(asyncapi_doc, event_hub_doc, event_type)
    assert not list(validator.iter_errors(envelope))


def test_mutation_a_bad_status_breaks_registry_event_validation(
    asyncapi_doc: dict[str, Any],
) -> None:
    """Mutation check: a status outside ``active|retired`` must fail the
    AsyncAPI enum — the drift test detects a payload status drift."""
    doc = {**_archetype_doc(), "status": "archived"}
    envelope = build_envelope(sc_events.archetype_event(doc), correlation_id="corr-1")
    event_hub_doc = _load(EVENT_HUB_ASYNC_PATH)
    validator = _asyncapi_validator(
        asyncapi_doc, event_hub_doc, "ArchetypeStateChangeEvent"
    )
    assert list(validator.iter_errors(envelope))
