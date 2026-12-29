"""Contract tests for add-four-date-model (task 6.1).

Three layers, all offline and deterministic:

1. **AsyncAPI body-schema validation of the emitted events.** The real event
   builders of the three components build envelopes that are validated against
   the message payload schemas in ``contracts/asyncapi/{product-ordering,
   orchestration,project-management}.yaml``:
   ``ProductOrderAttributeValueChangeEvent``, ``PlanItemDateChangeEvent``,
   ``PlanItemAtRiskRaisedEvent``, ``PlanItemAtRiskClearedEvent``,
   ``PlanJeopardyRaisedEvent``, ``PlanJeopardyClearedEvent``,
   ``SiteStateChangeEvent`` and the expanded ``MilestoneStateChangeEvent``.
   A small in-test JSON-Schema subset validator (the keywords the contracts
   actually use: ``$ref``, ``allOf``, ``type``, ``const``, ``enum``,
   ``required``, ``properties``, ``additionalProperties``, ``items``,
   ``minLength``/``maxLength``/``pattern``, ``minimum``/``maximum`` and
   ``format`` for ``date-time``/``uuid``) keeps the suite runnable without the
   ephemeral ``schemathesis``/``jsonschema_rs`` extras; the same schemas are
   re-checked against the contract's own ``examples`` (contract → code drift).
2. **Contract surface pins.** The six contracts carry the additive minor
   versions, the new fields/schemas/operations and the regenerated API clients
   include the new surface (no hand-written drift).
3. **Schemathesis conformance.** ``PATCH /productOrder/{id}`` (product-ordering
   WSGI harness) and the four forecast-override operations (project-management
   WSGI harness) are driven through the real routers and validated against the
   OpenAPI contracts. Schemathesis is provided ephemerally (the repository
   convention): the generated tests skip when it is not installed; run with
   ``uv run --with schemathesis pytest tests/contract/test_four_date_model_contract.py -q``.

Run (from the repository root)::

    uv run pytest tests/contract/test_four_date_model_contract.py -q
    uv run --with schemathesis pytest tests/contract/test_four_date_model_contract.py -q
"""

from __future__ import annotations

import json
import os
import re
import sys
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CONTRACTS = ROOT / "contracts"

# Make the contract-test harnesses importable. The harness imports insert the
# service source paths and install the in-process fakes; the orchestration
# source path is inserted explicitly for the event builders (the orchestration
# contract harness is not imported here).
sys.path.insert(0, str(ROOT / "tests" / "contract"))
sys.path.insert(0, str(ROOT / "services" / "orchestration" / "src"))

import product_ordering_wsgi as po  # noqa: E402
import project_management_wsgi as pm  # noqa: E402

from galaxy_common.events import EventSpec, build_envelope  # noqa: E402
from galaxy_common.scheduling_config import (  # noqa: E402
    SchedulingDefaults,
    parse_scheduling_defaults,
    reset_scheduling_defaults_reader,
    set_scheduling_defaults_reader,
)
from orchestration import events as orch_events  # noqa: E402
from product_ordering import events as po_events  # noqa: E402
from project_management import events as pm_events  # noqa: E402

_OPENAPI = {
    "product-ordering": CONTRACTS / "openapi" / "product-ordering.yaml",
    "orchestration": CONTRACTS / "openapi" / "orchestration.yaml",
    "project-management": CONTRACTS / "openapi" / "project-management.yaml",
}
_ASYNCAPI = {
    "product-ordering": CONTRACTS / "asyncapi" / "product-ordering.yaml",
    "orchestration": CONTRACTS / "asyncapi" / "orchestration.yaml",
    "project-management": CONTRACTS / "asyncapi" / "project-management.yaml",
}

#: The eight produced event types this change adds or expands.
NEW_EVENT_MESSAGES: tuple[tuple[str, str], ...] = (
    ("product-ordering", "ProductOrderAttributeValueChangeEvent"),
    ("orchestration", "PlanItemDateChangeEvent"),
    ("orchestration", "PlanItemAtRiskRaisedEvent"),
    ("orchestration", "PlanItemAtRiskClearedEvent"),
    ("orchestration", "PlanJeopardyRaisedEvent"),
    ("orchestration", "PlanJeopardyClearedEvent"),
    ("project-management", "SiteStateChangeEvent"),
    ("project-management", "MilestoneStateChangeEvent"),
)


def _load(path: Path) -> dict[str, Any]:
    text = path.read_text()
    parsed: dict[str, Any] = yaml.safe_load(text)
    return parsed


_DOC_CACHE: dict[Path, dict[str, Any]] = {}


def _doc(path: Path) -> dict[str, Any]:
    key = path.resolve()
    if key not in _DOC_CACHE:
        _DOC_CACHE[key] = _load(key)
    return _DOC_CACHE[key]


# ===========================================================================
# A small JSON Schema subset validator (the keywords the AsyncAPI contracts
# use) — no third-party dependency so the suite runs in the base uv env.
# ===========================================================================


def _resolve_ref(ref: str, base_doc_path: Path) -> tuple[dict[str, Any], Path]:
    if "#" in ref:
        file_part, _, fragment = ref.partition("#")
    else:
        file_part, fragment = ref, ""
    if file_part:
        target_path = (base_doc_path.parent / file_part).resolve()
    else:
        target_path = base_doc_path.resolve()
    document = _doc(target_path)
    node: Any = document
    pointer = fragment
    if pointer.startswith("/"):
        pointer = pointer[1:]
    if pointer:
        for part in pointer.split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            node = node[part]
    return node, target_path


def _is_type(value: Any, type_name: str) -> bool:
    if type_name == "object":
        return isinstance(value, dict)
    if type_name == "array":
        return isinstance(value, list)
    if type_name == "string":
        return isinstance(value, str)
    if type_name == "boolean":
        return isinstance(value, bool)
    if type_name == "null":
        return value is None
    if type_name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if type_name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return True


def _json_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left is right
    if isinstance(left, dict) and isinstance(right, dict):
        return set(left) == set(right) and all(
            _json_equal(left[k], right[k]) for k in left
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _json_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    return left == right


def _validate_format(value: str, fmt: str) -> str | None:
    if fmt == "date-time":
        candidate = value.replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(candidate)
        except ValueError:
            return f"{value!r} is not an RFC 3339 date-time"
        if parsed.tzinfo is None:
            return f"{value!r} is not a tz-aware date-time"
        return None
    if fmt == "uuid":
        try:
            uuid.UUID(value)
        except ValueError:
            return f"{value!r} is not a uuid"
        return None
    return None


def _validate(
    value: Any, schema: Any, doc_path: Path, pointer: str = "$"
) -> list[str]:
    """Validate ``value`` against ``schema``; returns a list of error strings."""
    if schema is True or schema is None:
        return []
    if schema is False:
        return [f"{pointer}: schema forbids any value"]

    errors: list[str] = []
    if "$ref" in schema:
        target, target_doc = _resolve_ref(schema["$ref"], doc_path)
        errors.extend(_validate(value, target, target_doc, pointer))
        # A $ref may carry sibling keywords (documentation only in practice).
        rest = {k: v for k, v in schema.items() if k != "$ref"}
        if rest:
            errors.extend(_validate(value, rest, doc_path, pointer))
        return errors

    if "allOf" in schema:
        for index, subschema in enumerate(schema["allOf"]):
            errors.extend(
                _validate(value, subschema, doc_path, f"{pointer}.allOf[{index}]")
            )
    if "anyOf" in schema:
        if not any(not _validate(value, s, doc_path, pointer) for s in schema["anyOf"]):
            errors.append(f"{pointer}: does not match any anyOf branch")
    if "oneOf" in schema:
        matches = sum(
            1 for s in schema["oneOf"] if not _validate(value, s, doc_path, pointer)
        )
        if matches != 1:
            errors.append(f"{pointer}: matches {matches} oneOf branches (expected 1)")
    if "not" in schema and not _validate(value, schema["not"], doc_path, pointer):
        errors.append(f"{pointer}: matches a forbidden schema")

    declared_type = schema.get("type")
    if declared_type is not None:
        allowed = (
            declared_type if isinstance(declared_type, list) else [declared_type]
        )
        if not any(_is_type(value, t) for t in allowed):
            errors.append(
                f"{pointer}: expected type {declared_type}, got {type(value).__name__}"
            )
            return errors  # no point applying keyword checks of the wrong type

    if "const" in schema and not _json_equal(value, schema["const"]):
        errors.append(f"{pointer}: does not match const {schema['const']!r}")
    if "enum" in schema and not any(_json_equal(value, e) for e in schema["enum"]):
        errors.append(f"{pointer}: {value!r} is not one of {schema['enum']!r}")

    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{pointer}: missing required property {key!r}")
        properties: dict[str, Any] = schema.get("properties", {})
        for key, sub in properties.items():
            if key in value:
                errors.extend(
                    _validate(value[key], sub, doc_path, f"{pointer}.{key}")
                )
        additional = schema.get("additionalProperties", True)
        extras = [key for key in value if key not in properties]
        if additional is False:
            for key in extras:
                errors.append(f"{pointer}: additional property {key!r} is not allowed")
        elif isinstance(additional, dict):
            for key in extras:
                errors.extend(
                    _validate(value[key], additional, doc_path, f"{pointer}.{key}")
                )

    if isinstance(value, list) and "items" in schema:
        items_schema = schema["items"]
        for index, item in enumerate(value):
            errors.extend(
                _validate(item, items_schema, doc_path, f"{pointer}[{index}]")
            )

    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{pointer}: shorter than minLength {schema['minLength']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(f"{pointer}: longer than maxLength {schema['maxLength']}")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            errors.append(f"{pointer}: does not match pattern {schema['pattern']!r}")
        if "format" in schema:
            fmt_error = _validate_format(value, schema["format"])
            if fmt_error:
                errors.append(f"{pointer}: {fmt_error}")

    if _is_type(value, "integer") or _is_type(value, "number"):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{pointer}: less than minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{pointer}: greater than maximum {schema['maximum']}")

    return errors


def _payload_schema(component: str, message_name: str) -> tuple[dict[str, Any], Path]:
    path = _ASYNCAPI[component]
    document = _doc(path)
    message = document["components"]["messages"][message_name]
    return message["payload"], path


def _assert_valid_envelope(component: str, message_name: str, envelope: dict[str, Any]) -> None:
    schema, path = _payload_schema(component, message_name)
    errors = _validate(envelope, schema, path, f"{component}.{message_name}")
    assert not errors, (
        f"{message_name} envelope violates the AsyncAPI payload schema:\n"
        + "\n".join(errors)
    )


# ===========================================================================
# Fixtures: fixed scheduling defaults + moto-backed idempotency tables
# ===========================================================================


class _FixedDefaults:
    """Deterministic scheduling-defaults provider (no SSM access in tests)."""

    def __init__(self, *, at_risk_window_days: int = 0) -> None:
        self._defaults: SchedulingDefaults = parse_scheduling_defaults(
            json.dumps(
                {
                    "defaultLeadTimeDays": 14,
                    "atRiskWindowDays": at_risk_window_days,
                }
            )
        )

    def get(self) -> SchedulingDefaults:
        return self._defaults


@pytest.fixture(autouse=True)
def _scheduling_defaults() -> Iterator[None]:
    set_scheduling_defaults_reader(_FixedDefaults())
    yield
    reset_scheduling_defaults_reader()


_moto_idempotency_active = False


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_tables() -> Iterator[None]:
    """One moto-backed DynamoDB with both harnesses' idempotency tables.

    ``idempotency_table_env()`` swaps the shared ``IDEMPOTENCY_TABLE_NAME``
    for the wrapped block, so each harness's commands persist into its own
    table.
    """
    import boto3
    from moto import mock_aws

    global _moto_idempotency_active
    with mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-2")
        for table in (po.IDEMPOTENCY_TABLE, pm.IDEMPOTENCY_TABLE):
            client.create_table(
                TableName=table,
                KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST",
            )
        _moto_idempotency_active = True
        try:
            yield
        finally:
            _moto_idempotency_active = False


def _clear_table(table: str) -> None:
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    desc = client.describe_table(TableName=table)["Table"]
    key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
    start_key: dict[str, Any] | None = None
    while True:
        resp = client.scan(
            TableName=table,
            **({"ExclusiveStartKey": start_key} if start_key else {}),
        )
        for item in resp.get("Items", []):
            client.delete_item(TableName=table, Key={a: item[a] for a in key_attrs})
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            break


def _clear_idempotency_tables() -> None:
    for table in (po.IDEMPOTENCY_TABLE, pm.IDEMPOTENCY_TABLE):
        _clear_table(table)


# ===========================================================================
# 1. Contract surface pins
# ===========================================================================


def test_contract_versions_are_the_additive_minor_bumps() -> None:
    """The six contracts carry the additive minor versions of the LLD."""
    expected_openapi = {
        "product-ordering": "1.4.0",
        "orchestration": "1.2.0",
        "project-management": "1.5.0",
    }
    expected_asyncapi = {
        "product-ordering": "1.1.0",
        "orchestration": "1.1.0",
        "project-management": "1.3.0",
    }
    for component, version in expected_openapi.items():
        doc = _doc(_OPENAPI[component])
        assert doc["info"]["version"] == version, component
    for component, version in expected_asyncapi.items():
        doc = _doc(_ASYNCAPI[component])
        assert doc["info"]["version"] == version, component


def test_product_ordering_contract_exposes_expected_completion_date_and_authorization() -> None:
    """``ProductOrder.expectedCompletionDate``, the closed ``ProductOrderUpdate``
    allowlist and the field-scoped Cedar note are in the contract."""
    doc = _doc(_OPENAPI["product-ordering"])
    schemas = doc["components"]["schemas"]
    assert "expectedCompletionDate" in schemas["ProductOrder"]["properties"]
    update_props = schemas["ProductOrderUpdate"]["properties"]
    assert "expectedCompletionDate" in update_props
    assert schemas["ProductOrderUpdate"]["additionalProperties"] is False
    patch = doc["paths"]["/productOrder/{id}"]["patch"]
    assert patch["operationId"] == "updateProductOrder"
    description = patch.get("description", "")
    assert "setProductOrderCommitmentDate" in description
    assert "ProductOrderAttributeValueChangeEvent" in description


def test_orchestration_contract_exposes_four_dates_basis_and_derived_status() -> None:
    """The TMF701 ``Job`` read carries the four dates, SLA basis + source,
    derived status and jeopardy sources; ``ProcessFlow`` carries the snapshot."""
    doc = _doc(_OPENAPI["orchestration"])
    schemas = doc["components"]["schemas"]
    job = schemas["Job"]
    for field in (
        "productOrderItemId",
        "jeopardySources",
        "requestedDate",
        "committedDate",
        "forecastDate",
        "actualDate",
        "slaBasisDate",
        "slaBasisSource",
        "derivedStatus",
        "atRisk",
        "overdue",
        "dueDate",
    ):
        assert field in job["properties"], f"Job lacks {field}"
    process_flow = schemas["ProcessFlow"]
    for field in ("acceptanceDate", "leadTimeDays"):
        assert field in process_flow["properties"], f"ProcessFlow lacks {field}"
    assert set(job["properties"]) >= {"requestedDate", "committedDate", "forecastDate"}


def test_project_management_contract_exposes_four_dates_filter_and_override() -> None:
    """``Milestone``/``SiteService``/``ProjectSite`` carry the new fields, the
    milestone list has the closed ``derivedStatus`` filter and the four
    forecast-override operations exist with a closed ``ForecastOverrideSet``."""
    doc = _doc(_OPENAPI["project-management"])
    schemas = doc["components"]["schemas"]
    milestone = schemas["Milestone"]["properties"]
    for field in (
        "requestedDate",
        "committedDate",
        "forecastDate",
        "actualDate",
        "slaBasisDate",
        "slaBasisSource",
        "derivedStatus",
        "forecastOverridden",
        "forecastOverride",
        "dueDate",
        "achievedDate",
    ):
        assert field in milestone, f"Milestone lacks {field}"
    site_service = schemas["SiteService"]["properties"]
    for field in (
        "siteId",
        "requestedDate",
        "committedDate",
        "forecastDate",
        "computedForecastDate",
        "actualDate",
        "slaBasisDate",
        "slaBasisSource",
        "derivedStatus",
        "forecastOverridden",
        "forecastOverride",
    ):
        assert field in site_service, f"SiteService lacks {field}"
    project_site = schemas["ProjectSite"]["properties"]
    for field in (
        "requestedDate",
        "committedDate",
        "forecastDate",
        "actualDate",
        "slaBasisDate",
        "slaBasisSource",
        "siteLeadTimeDays",
        "derivedStatus",
    ):
        assert field in project_site, f"ProjectSite lacks {field}"

    override = schemas["ForecastOverrideSet"]
    assert override["additionalProperties"] is False
    assert set(override["required"]) == {"forecastDate", "reason"}

    paths = doc["paths"]
    operation_ids = set()
    for path, item in paths.items():
        for method, operation in item.items():
            if isinstance(operation, dict) and "operationId" in operation:
                operation_ids.add(operation["operationId"])
    for op_id in (
        "setMilestoneForecastOverride",
        "clearMilestoneForecastOverride",
        "setSiteServiceForecastOverride",
        "clearSiteServiceForecastOverride",
    ):
        assert op_id in operation_ids, f"missing operation {op_id}"

    # Milestone list is filterable by the closed derived-status enum.
    list_params = (
        paths["/tmf-api/projectManagement/v5/milestone"]["get"]["parameters"]
    )
    resolved_params = []
    for param in list_params:
        if "$ref" in param:
            ref_name = param["$ref"].rsplit("/", 1)[-1]
            resolved_params.append(doc["components"]["parameters"][ref_name])
        else:
            resolved_params.append(param)
    derived = next(
        (p for p in resolved_params if p.get("name") == "derivedStatus"), None
    )
    assert derived is not None
    assert derived["schema"]["enum"] == sorted(
        ["complete", "cancelled", "rejected", "jeopardyHeld", "overdue", "atRisk", "onTrack"]
    ) or set(derived["schema"]["enum"]) == {
        "complete",
        "cancelled",
        "rejected",
        "jeopardyHeld",
        "overdue",
        "atRisk",
        "onTrack",
    }


def test_asyncapi_contracts_document_the_new_event_types() -> None:
    """The channels and message schemas for every new/expanded event exist,
    the type/source consts follow the platform convention and the consumed
    channels are present."""
    docs = {c: _doc(p) for c, p in _ASYNCAPI.items()}
    for component, message_name in NEW_EVENT_MESSAGES:
        doc = docs[component]
        assert message_name in doc["components"]["messages"], (
            f"{component} lacks message {message_name}"
        )
        payload = doc["components"]["messages"][message_name]["payload"]
        props = payload["properties"]
        assert props["type"]["const"] == f"galaxy.{component}.{message_name}"
        assert props["source"]["const"] == f"urn:galaxy:{component}"
        assert "correlationid" in payload["required"]
        assert payload["examples"], f"{message_name} carries no contract example"

    # Orchestration: three new produced types + consumed attribute-change channel.
    orch_channels = docs["orchestration"]["channels"]
    assert {"planItemDateChange", "planItemAtRiskRaised", "planItemAtRiskCleared"} <= set(
        orch_channels
    )
    assert "productOrderAttributeValueChange" in orch_channels
    # Project management: new SiteStateChangeEvent + consumed channels.
    pm_channels = docs["project-management"]["channels"]
    assert "siteStateChange" in pm_channels
    assert {"productOrderAttributeValueChange", "orchestrationPlanItemEvents"} <= set(
        pm_channels
    )
    # Jeopardy reason vocabulary grown.
    jeopardy_body = docs["orchestration"]["components"]["schemas"]["PlanJeopardyEventBody"]
    plan_item = jeopardy_body["properties"]["planItem"]["properties"]
    assert "productOrderItemId" in plan_item
    assert "slaBasisDate" in plan_item
    reason_description = plan_item["reason"]["description"]
    for reason in (
        "forecast-slippage",
        "order-held",
        "hold-released",
        "fallout",
        "recovered",
        "overdue-basis-arrived",
    ):
        assert reason in reason_description, (
            f"jeopardy reason vocabulary lacks {reason}"
        )


def test_generated_api_clients_include_the_new_contract_surface() -> None:
    """The generated TypeScript clients carry the new fields and operations
    (no hand-written drift: the generated files are checked for the tokens)."""
    generated = ROOT / "packages" / "api-clients" / "src" / "generated"
    tokens = {
        "product-ordering.ts": [
            "expectedCompletionDate",
            "ProductOrderAttributeValueChangeEvent",
        ],
        "orchestration.ts": [
            "slaBasisSource",
            "derivedStatus",
            "requestedDate",
            "committedDate",
            "forecastDate",
            "actualDate",
        ],
        "project-management.ts": [
            "slaBasisSource",
            "derivedStatus",
            "forecastOverride",
            "setMilestoneForecastOverride",
            "setSiteServiceForecastOverride",
        ],
    }
    for filename, expected in tokens.items():
        text = (generated / filename).read_text()
        for token in expected:
            assert token in text, f"{filename} lacks generated token {token}"


# ===========================================================================
# 2. Emitted AsyncAPI payloads validate against the contract schemas
# ===========================================================================

_PO_ID = "a1b2c3d4-0000-4000-8000-000000000001"
_PLAN_ID = "f1e2d3c4-0000-4000-8000-000000000001"
_ITEM_ID = "9a8b7c6d-0000-4000-8000-00000000000a"
_MILESTONE_ID = "a1000000-0000-4000-8000-000000000301"
_SITE_ID = "a1000000-0000-4000-8000-000000000011"
_CORRELATION = "corr-contract-1"


def _plan_item_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": _ITEM_ID,
        "plan_id": _PLAN_ID,
        "product_order_id": _PO_ID,
        "product_order_item_id": "poi-1",
        "site_id": "site-a",
        "requested_date": "2027-03-31T00:00:00+00:00",
        "committed_date": "2027-02-20T00:00:00+00:00",
        "forecast_date": "2027-02-25T00:00:00+00:00",
        "actual_date": None,
        "sla_basis_date": "2027-02-20T00:00:00+00:00",
        "sla_basis_source": "committed",
        "derived_status": "atRisk",
        "due_date": "2027-03-31T00:00:00+00:00",
        "jeopardy": True,
    }
    row.update(overrides)
    return row


def _milestone_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": _MILESTONE_ID,
        "state": "pending",
        "jeopardy": False,
        "jeopardy_reason": None,
        "requested_date": "2027-03-31T00:00:00+00:00",
        "committed_date": "2027-02-20T00:00:00+00:00",
        "computed_forecast_date": "2027-02-25T00:00:00+00:00",
        "actual_date": None,
        "due_date": "2027-03-31T00:00:00+00:00",
        "achieved_at": None,
        "sla_basis_date": "2027-02-20T00:00:00+00:00",
        "sla_basis_source": "committed",
        "derived_status": "atRisk",
        "forecast_override_date": None,
        "forecast_override_reason": "vendor confirmed earlier delivery",
        "forecast_override_actor": "pm-1",
        "forecast_override_at": None,
    }
    row.update(overrides)
    return row


def _site_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": _SITE_ID,
        "customer_project_id": "a1000000-0000-4000-8000-000000000001",
        "rolled_up_status": "inProgress",
        "requested_date": "2027-03-31T00:00:00+00:00",
        "committed_date": "2027-02-20T00:00:00+00:00",
        "computed_forecast_date": "2027-02-25T00:00:00+00:00",
        "actual_date": None,
        "sla_basis_date": "2027-02-20T00:00:00+00:00",
        "sla_basis_source": "committed",
        "site_lead_time_days": 14,
        "derived_status": "atRisk",
    }
    row.update(overrides)
    return row


def _spec_for(component: str, message_name: str) -> EventSpec:
    if component == "product-ordering":
        return po_events.attribute_value_change_spec(
            order_id=_PO_ID,
            expected_completion_date="2027-02-20T00:00:00+00:00",
            requested_completion_date="2027-03-31T00:00:00+00:00",
            changed_fields=["expectedCompletionDate"],
        )
    if component == "orchestration":
        item = _plan_item_row()
        if message_name == "PlanItemDateChangeEvent":
            return orch_events.item_date_change_spec(item)
        if message_name == "PlanItemAtRiskRaisedEvent":
            return orch_events.item_at_risk_raised_spec(
                item, reason="forecast-past-basis"
            )
        if message_name == "PlanItemAtRiskClearedEvent":
            return orch_events.item_at_risk_cleared_spec(
                item, reason="committed-date-extended"
            )
        if message_name == "PlanJeopardyRaisedEvent":
            return orch_events.jeopardy_raised_spec(item, reason="forecast-slippage")
        if message_name == "PlanJeopardyClearedEvent":
            return orch_events.jeopardy_cleared_spec(item, reason="hold-released")
    if component == "project-management":
        if message_name == "SiteStateChangeEvent":
            return pm_events.site_state_change_spec(row=_site_row(), order_id=_PO_ID)
        if message_name == "MilestoneStateChangeEvent":
            return pm_events.milestone_state_change_spec(
                row=_milestone_row(
                    forecast_override_date="2027-02-05T00:00:00+00:00"
                ),
                order_id=_PO_ID,
            )
    raise AssertionError(f"no builder for {component}.{message_name}")


@pytest.mark.parametrize(
    ("component", "message_name"),
    NEW_EVENT_MESSAGES,
)
def test_emitted_event_payload_validates_against_the_asyncapi_schema(
    component: str, message_name: str
) -> None:
    """The real builder's envelope validates against the AsyncAPI payload
    schema and carries the platform envelope invariants."""
    spec = _spec_for(component, message_name)
    envelope = build_envelope(spec, correlation_id=_CORRELATION)
    _assert_valid_envelope(component, message_name, envelope)

    assert envelope["specversion"] == "1.0"
    assert envelope["source"] == f"urn:galaxy:{component}"
    assert envelope["type"] == f"galaxy.{component}.{message_name}"
    assert envelope["subject"] == spec.subject
    assert envelope["datacontenttype"] == "application/json"
    assert envelope["correlationid"] == _CORRELATION
    assert envelope["orderid"] == _PO_ID
    assert envelope["id"] == envelope["data"]["eventId"]
    assert envelope["data"]["eventType"] == message_name
    assert envelope["data"]["correlationId"] == _CORRELATION


def test_attribute_value_change_event_job_and_dates_shape() -> None:
    """The product-ordering event carries the order id, both post-change dates
    and the changed-fields list; an unset date is null."""
    spec = po_events.attribute_value_change_spec(
        order_id=_PO_ID,
        expected_completion_date=None,
        requested_completion_date="2027-04-15T00:00:00+00:00",
        changed_fields=["requestedCompletionDate"],
    )
    envelope = build_envelope(spec, correlation_id=_CORRELATION)
    _assert_valid_envelope(
        "product-ordering", "ProductOrderAttributeValueChangeEvent", envelope
    )
    body = envelope["data"]["event"]["productOrder"]
    assert body["id"] == _PO_ID
    assert body["expectedCompletionDate"] is None
    assert body["requestedCompletionDate"] == "2027-04-15T00:00:00+00:00"
    assert body["changedFields"] == ["requestedCompletionDate"]
    assert envelope["subject"] == _PO_ID
    assert envelope["orderid"] == _PO_ID


def test_plan_item_at_risk_and_date_change_bodies_carry_the_new_fields() -> None:
    """The orchestration new payloads carry the item id, plan id, the four
    dates / basis and the derived status."""
    date_envelope = build_envelope(
        orch_events.item_date_change_spec(_plan_item_row()),
        correlation_id=_CORRELATION,
    )
    item = date_envelope["data"]["event"]["planItem"]
    assert item["id"] == _ITEM_ID
    assert item["planId"] == _PLAN_ID
    assert item["productOrderItemId"] == "poi-1"
    assert item["requestedDate"] == "2027-03-31T00:00:00+00:00"
    assert item["committedDate"] == "2027-02-20T00:00:00+00:00"
    assert item["forecastDate"] == "2027-02-25T00:00:00+00:00"
    assert item["actualDate"] is None
    assert item["slaBasisDate"] == "2027-02-20T00:00:00+00:00"
    assert item["slaBasisSource"] == "committed"
    assert item["derivedStatus"] == "atRisk"
    assert date_envelope["subject"] == _ITEM_ID
    assert date_envelope["orderid"] == _PO_ID

    at_risk = build_envelope(
        orch_events.item_at_risk_raised_spec(
            _plan_item_row(), reason="forecast-past-basis"
        ),
        correlation_id=_CORRELATION,
    )
    body = at_risk["data"]["event"]["planItem"]
    assert body["atRisk"] is True
    assert body["reason"] == "forecast-past-basis"
    assert body["slaBasisDate"] == "2027-02-20T00:00:00+00:00"
    assert at_risk["subject"] == _ITEM_ID

    cleared = build_envelope(
        orch_events.item_at_risk_cleared_spec(
            _plan_item_row(derived_status="onTrack"),
            reason="committed-date-extended",
        ),
        correlation_id=_CORRELATION,
    )
    assert cleared["data"]["event"]["planItem"]["atRisk"] is False
    assert cleared["data"]["event"]["planItem"]["reason"] == "committed-date-extended"


@pytest.mark.parametrize(
    "reason",
    [
        "forecast-slippage",
        "order-held",
        "hold-released",
        "fallout",
        "recovered",
        "overdue-basis-arrived",
        "completed-within-due-date",
        "wait-timeout",
        "sweeper-threshold",
    ],
)
def test_plan_jeopardy_events_validate_with_every_documented_reason(reason: str) -> None:
    """Both jeopardy events validate for every reason in the grown vocabulary
    and carry the productOrderItemId and slaBasisDate additions."""
    for builder in (orch_events.jeopardy_raised_spec, orch_events.jeopardy_cleared_spec):
        message = (
            "PlanJeopardyRaisedEvent"
            if builder is orch_events.jeopardy_raised_spec
            else "PlanJeopardyClearedEvent"
        )
        envelope = build_envelope(
            builder(_plan_item_row(), reason=reason), correlation_id=_CORRELATION
        )
        _assert_valid_envelope("orchestration", message, envelope)
        body = envelope["data"]["event"]["planItem"]
        assert body["reason"] == reason
        assert body["productOrderItemId"] == "poi-1"
        assert body["slaBasisDate"] == "2027-02-20T00:00:00+00:00"


def test_milestone_event_carries_four_dates_basis_status_and_no_override_reason() -> None:
    """The expanded milestone payload carries dates, basis, derived status and
    ``forecastOverridden``; the override ``reason`` never appears in it."""
    reason = "vendor confirmed earlier delivery"
    envelope = build_envelope(
        pm_events.milestone_state_change_spec(
            row=_milestone_row(
                forecast_override_date="2027-02-05T00:00:00+00:00",
                derived_status="onTrack",
            ),
            order_id=_PO_ID,
        ),
        correlation_id=_CORRELATION,
    )
    _assert_valid_envelope(
        "project-management", "MilestoneStateChangeEvent", envelope
    )
    body = envelope["data"]["event"]["milestone"]
    assert body["id"] == _MILESTONE_ID
    assert body["requestedDate"] == "2027-03-31T00:00:00+00:00"
    assert body["committedDate"] == "2027-02-20T00:00:00+00:00"
    assert body["forecastDate"] == "2027-02-05T00:00:00+00:00"
    assert body["slaBasisDate"] == "2027-02-20T00:00:00+00:00"
    assert body["slaBasisSource"] == "committed"
    assert body["derivedStatus"] == "onTrack"
    assert body["forecastOverridden"] is True
    assert envelope["subject"] == _MILESTONE_ID
    assert envelope["orderid"] == _PO_ID
    assert reason not in json.dumps(envelope)


def test_site_state_change_event_carries_site_dates_basis_lead_time_and_status() -> None:
    """``SiteStateChangeEvent`` validates and carries the site id, the four
    dates, SLA basis, site lead time and derived status."""
    envelope = build_envelope(
        pm_events.site_state_change_spec(row=_site_row(), order_id=_PO_ID),
        correlation_id=_CORRELATION,
    )
    _assert_valid_envelope("project-management", "SiteStateChangeEvent", envelope)
    body = envelope["data"]["event"]["site"]
    assert body["id"] == _SITE_ID
    assert body["requestedDate"] == "2027-03-31T00:00:00+00:00"
    assert body["committedDate"] == "2027-02-20T00:00:00+00:00"
    assert body["forecastDate"] == "2027-02-25T00:00:00+00:00"
    assert body["slaBasisDate"] == "2027-02-20T00:00:00+00:00"
    assert body["slaBasisSource"] == "committed"
    assert body["siteLeadTimeDays"] == 14
    assert body["derivedStatus"] == "atRisk"
    assert envelope["subject"] == _SITE_ID
    assert envelope["orderid"] == _PO_ID


@pytest.mark.parametrize(("component", "message_name"), NEW_EVENT_MESSAGES)
def test_contract_examples_validate_against_the_payload_schema(
    component: str, message_name: str
) -> None:
    """Contract → code drift: each message's own ``examples`` validate against
    the same payload schema the code's envelope is checked against."""
    path = _ASYNCAPI[component]
    document = _doc(path)
    message = document["components"]["messages"][message_name]
    schema = message["payload"]
    examples = schema.get("examples") or []
    assert examples, f"{message_name} carries no contract example"
    for example in examples:
        errors = _validate(
            example["payload"], schema, path, f"{message_name}.{example.get('name')}"
        )
        assert not errors, (
            f"contract example {example.get('name')!r} of {message_name} violates "
            f"the payload schema:\n" + "\n".join(errors)
        )


# ===========================================================================
# 3. Real handlers emit contract-valid envelopes
# ===========================================================================


def _po_seed_order(dsql: Any, *, state: str = "inProgress") -> str:
    order_id = str(uuid.uuid4())
    dsql.seed(
        "product_order",
        [
            {
                "id": order_id,
                "external_id": "po-contract-1",
                "state": state,
                "category": "enterprise",
                "description": "Contract probe",
                "priority": None,
                "requested_start_date": None,
                "requested_completion_date": "2027-03-31T00:00:00+00:00",
                "expected_completion_date": None,
                "order_payload": {"@type": "ProductOrder"},
                "created_at": "2027-01-15T00:00:00+00:00",
                "updated_at": "2027-01-15T00:00:00+00:00",
            }
        ],
    )
    return order_id


def test_real_patch_date_change_publishes_one_contract_valid_event() -> None:
    """PATCH /productOrder/{id} emits exactly one
    ``ProductOrderAttributeValueChangeEvent`` that validates against the
    AsyncAPI payload schema."""
    with po.caller_injection(), po.idempotency_table_env():
        po.reset_harness()
        _clear_idempotency_tables()
        order_id = _po_seed_order(po.dsql())
        result = po.call(
            "PATCH",
            f"/tmf-api/productOrderingManagement/v5/productOrder/{order_id}",
            headers={
                "Content-Type": "application/merge-patch+json",
                "X-Correlation-Id": _CORRELATION,
            },
            json_body={"expectedCompletionDate": "2027-02-20T00:00:00Z"},
        )
        assert result.status == 200, result.body
        assert result.body["expectedCompletionDate"] == "2027-02-20T00:00:00+00:00"
        envelopes = po.published_envelopes()
        assert len(envelopes) == 1
        envelope = envelopes[0]
        _assert_valid_envelope(
            "product-ordering", "ProductOrderAttributeValueChangeEvent", envelope
        )
        assert envelope["subject"] == order_id
        assert envelope["orderid"] == order_id
        assert envelope["correlationid"] == _CORRELATION
        assert envelope["data"]["event"]["productOrder"]["changedFields"] == [
            "expectedCompletionDate"
        ]


def test_real_milestone_override_publishes_one_contract_valid_event() -> None:
    """PUT /milestone/{id}/forecastOverride emits exactly one
    ``MilestoneStateChangeEvent`` validating against the AsyncAPI schema, and
    the override reason is not in the event."""
    reason = "vendor confirmed earlier delivery"
    with pm.caller_injection(), pm.idempotency_table_env():
        pm.reset_harness()
        _clear_idempotency_tables()
        conn = pm.dsql()
        # Seed the four-date facts the override recomputes against.
        for row in conn.tables.get("project_order", []):
            if row.get("order_id") == "po-1":
                row["acceptance_date"] = "2027-01-15T00:00:00+00:00"
                row["lead_time_days"] = 14
                row["expected_completion_date"] = "2027-02-20T00:00:00+00:00"
                row["product_dependencies"] = []
        for row in conn.tables.get("project_order_item", []):
            row["requested_date"] = "2027-03-31T00:00:00+00:00"
            row["committed_date"] = "2027-02-20T00:00:00+00:00"
            row["computed_forecast_date"] = "2027-02-25T00:00:00+00:00"
            row["sla_basis_date"] = "2027-02-20T00:00:00+00:00"
            row["sla_basis_source"] = "committed"
            row["derived_status"] = "atRisk"
        for row in conn.tables.get("project_milestone", []):
            if row.get("id") == pm.MS_A_ID:
                row["requested_date"] = "2027-03-31T00:00:00+00:00"
                row["committed_date"] = "2027-02-20T00:00:00+00:00"
                row["computed_forecast_date"] = "2027-02-25T00:00:00+00:00"
                row["sla_basis_date"] = "2027-02-20T00:00:00+00:00"
                row["sla_basis_source"] = "committed"
                row["derived_status"] = "atRisk"

        result = pm.call(
            "PUT",
            f"/tmf-api/projectManagement/v5/milestone/{pm.MS_A_ID}/forecastOverride",
            headers={
                "Idempotency-Key": "contract-override-1",
                "X-Correlation-Id": _CORRELATION,
            },
            json_body={
                "forecastDate": "2027-02-05T00:00:00Z",
                "reason": reason,
            },
        )
        assert result.status == 200, result.body
        assert result.body["forecastOverridden"] is True
        assert result.body["forecastDate"] == "2027-02-05T00:00:00+00:00"
        assert result.body["forecastOverride"]["reason"] == reason
        assert result.body["computedForecastDate"] == "2027-02-25T00:00:00+00:00"
        envelopes = pm.published_envelopes()
        assert len(envelopes) == 1
        envelope = envelopes[0]
        assert envelope["type"] == "galaxy.project-management.MilestoneStateChangeEvent"
        _assert_valid_envelope(
            "project-management", "MilestoneStateChangeEvent", envelope
        )
        body = envelope["data"]["event"]["milestone"]
        assert body["id"] == str(pm.MS_A_ID)
        assert body["forecastOverridden"] is True
        assert body["forecastDate"] == "2027-02-05T00:00:00+00:00"
        assert envelope["correlationid"] == _CORRELATION
        assert envelope["orderid"] == "po-1"
        assert reason not in json.dumps(envelope)


# ===========================================================================
# 4. Schemathesis conformance (ephemeral dependency)
# ===========================================================================

try:  # pragma: no cover — availability depends on the ephemeral --with extra
    import schemathesis  # type: ignore[import-not-found]
    from hypothesis import settings as _hypothesis_settings
    from schemathesis.pytest import parametrize
    from schemathesis.specs.openapi.checks import (
        ignored_auth,
        negative_data_rejection,
        positive_data_acceptance,
        unsupported_method,
    )

    _HAS_SCHEMATHESIS = True
except ImportError:  # pragma: no cover
    _HAS_SCHEMATHESIS = False


if _HAS_SCHEMATHESIS:
    _hypothesis_settings.register_profile(
        "galaxy-contract",
        derandomize=True,
        database=None,
        deadline=None,
    )
    _hypothesis_settings.load_profile("galaxy-contract")

    @schemathesis.hook
    def before_call(ctx: object, case: object, **_kwargs: object) -> None:
        """Empty both idempotency tables before every generated case (the
        generated negative case inherits the positive key; without the reset
        the gateway would replay the stored 201/200)."""
        if not _moto_idempotency_active:
            return
        _clear_idempotency_tables()

    # Only the five changed/added operations are driven; the rest of each
    # contract is already covered by the delivered contract modules.
    _po_schema = schemathesis.openapi.from_wsgi("/openapi.json", po.app).include(
        operation_id="updateProductOrder"
    )
    _pm_schema = schemathesis.openapi.from_wsgi("/openapi.json", pm.app).include(
        operation_id=[
            "setMilestoneForecastOverride",
            "clearMilestoneForecastOverride",
            "setSiteServiceForecastOverride",
            "clearSiteServiceForecastOverride",
        ]
    )

    @parametrize(product_ordering_patch=_po_schema)
    def test_update_product_order_conforms_to_contract(case: Any) -> None:
        """Schemathesis validates status-code conformance, content type, the
        TMF Error schema on failures and the ProductOrder schema on success
        for ``PATCH /productOrder/{id}``.

        Exclusions mirror the delivered contract module: ``unsupported_method``
        (the router answers a TMF 404), ``ignored_auth`` (the harness injects
        the verified caller) and ``positive_data_acceptance`` (a schema-valid
        patch can reference a nonexistent order → correct 404, and the harness
        seeds no order; ``fields=``/validation are domain-checked correctly).
        """
        po.reset_harness()
        with po.caller_injection(), po.idempotency_table_env():
            case.call_and_validate(
                excluded_checks=[
                    unsupported_method,
                    ignored_auth,
                    positive_data_acceptance,
                ]
            )

    @parametrize(project_management_overrides=_pm_schema)
    def test_forecast_override_operations_conform_to_contract(case: Any) -> None:
        """Schemathesis validates the four forecast-override operations against
        ``contracts/openapi/project-management.yaml`` (closed
        ``ForecastOverrideSet``, ``Idempotency-Key`` required, TMF Error on
        failures, Milestone/SiteService resources on success).

        ``positive_data_acceptance`` is excluded: a schema-valid target id may
        reference no seeded milestone/site service (correct 404), and the
        harness's seeded rows carry legacy dates (domain-validated).

        ``negative_data_rejection`` is excluded for the clear operations only:
        a generated ``DELETE`` with an unexpected query/body is accepted as a
        clear of the seeded target (the command payload is not read for a
        DELETE — the contract declares no request body for it).
        """
        pm.reset_harness()
        excluded: list[Any] = [
            unsupported_method,
            ignored_auth,
            positive_data_acceptance,
        ]
        if getattr(case.operation, "method", "").upper() == "DELETE":
            excluded.append(negative_data_rejection)
        with pm.caller_injection(), pm.idempotency_table_env():
            case.call_and_validate(excluded_checks=excluded)

else:  # pragma: no cover

    def test_update_product_order_schemathesis_is_available() -> None:
        pytest.skip(
            "schemathesis is not installed in the base environment; run "
            "`uv run --with schemathesis pytest tests/contract/test_four_date_model_contract.py -q`"
        )

    def test_forecast_override_operations_schemathesis_is_available() -> None:
        pytest.skip(
            "schemathesis is not installed in the base environment; run "
            "`uv run --with schemathesis pytest tests/contract/test_four_date_model_contract.py -q`"
        )
