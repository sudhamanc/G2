"""Contract tests for ``scripts/demo-walking-skeleton.py`` (tasks 4.2; design
``Test design hooks › Contract test``; threat-model V-6, T2).

Every payload the demo script sends and every shape it parses is derived from
the script itself: the CLI is run with ``--outputs <temp> --dry-run --run-id
demo1`` against a blocking runtime (a network call would fail the test) and the
printed JSON document is the input to every contract assertion below. There is
no hand-copied duplicate fixture that can drift from the script.

Each assertion resolves the schema from the repository contract documents
(``contracts/openapi/*.yaml``, ``contracts/asyncapi/event-hub.yaml``); no
inline copy of a schema is embedded here. The validator is a small JSON-Schema
2020-12 subset (stdlib + ``pyyaml`` only, the keywords the consumed contracts
use) so the suite runs with ``uv run pytest tests/contract/
test_walking_skeleton_demo.py -q`` and no optional contract dependency.

The fulfillment pattern is additionally validated by the delivered DSL
validator ``galaxy_fulfillment_dsl.validate.validate`` (must return zero
issues), with a mutation check proving the validator call is not vacuous.

Run (from the repository root)::

    uv run pytest tests/contract/test_walking_skeleton_demo.py -q
"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import math
import re
import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = ROOT / "scripts" / "demo-walking-skeleton.py"

CONTRACT_DOCS = {
    "integration-hub": ROOT / "contracts" / "openapi" / "integration-hub.yaml",
    "service-catalog": ROOT / "contracts" / "openapi" / "service-catalog.yaml",
    "product-catalog": ROOT / "contracts" / "openapi" / "product-catalog.yaml",
    "product-ordering": ROOT / "contracts" / "openapi" / "product-ordering.yaml",
    "event-hub": ROOT / "contracts" / "openapi" / "event-hub.yaml",
    "identity-access": ROOT / "contracts" / "openapi" / "identity-access.yaml",
    "event-hub-asyncapi": ROOT / "contracts" / "asyncapi" / "event-hub.yaml",
}

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

#: The 12 pinned mapping ids (6 per system).
EXPECTED_MAPPING_IDS = {
    "cosmos-activate-req",
    "cosmos-activate-resp",
    "cosmos-activate-status",
    "cosmos-getwork-resp",
    "cosmos-cancel-req",
    "cosmos-listwork-req",
    "oso-activate-req",
    "oso-activate-resp",
    "oso-activate-status",
    "oso-getwork-resp",
    "oso-cancel-req",
    "oso-listwork-req",
}

#: Step kinds that would expand into a non-executable plan item (design C-2).
NON_CALL_SYSTEM_KINDS = {
    "fanOut",
    "waitForEvent",
    "manualTask",
    "approval",
    "timer",
    "compensation",
}

#: Secret-shaped key/value shapes the seeded DLQ body must not carry (V-6).
SECRET_SHAPE_RE = re.compile(
    r"(?i)(password|passwd|secret[_-]?key|access[_-]?token|api[_-]?key|"
    r"authorization|bearer\s+[a-z0-9])"
)


# ===========================================================================
# Module loading and the dry-run document (the single source of payloads)
# ===========================================================================


def _load_demo_module() -> Any:
    """Load ``scripts/demo-walking-skeleton.py`` as a module (3.9-compatible)."""
    spec = spec_from_file_location("demo_walking_skeleton_contract", SCRIPT_PATH)
    if spec is None or spec.loader is None:  # pragma: no cover
        raise ImportError(f"cannot load {SCRIPT_PATH}")
    module = module_from_spec(spec)
    # dataclasses on python 3.9 need the module registered in sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _outputs() -> dict[str, Any]:
    """Stack outputs fixture: every API base is a guarded us-east-2 execute-api host."""

    def api(name: str) -> str:
        return f"https://{name}.execute-api.us-east-2.amazonaws.com"

    return {
        "Galaxy-dev-Identity": {
            "UserPoolDomain": "galaxy-dev-auth",
            "UserPoolId": "us-east-2_ABC123",
            "UserPoolClientId": "client-web-test",
        },
        "Galaxy-dev-IntegrationHub": {"ApiUrl": api("integration-hub")},
        "Galaxy-dev-EventHub": {"EventHubApiUrl": api("event-hub")},
        "Galaxy-dev-ProductCatalog": {"ApiEndpoint": api("product-catalog")},
        "Galaxy-dev-ServiceCatalog": {"ApiEndpoint": api("service-catalog")},
        "Galaxy-dev-ProductOrdering": {"ApiEndpoint": api("product-ordering")},
        "Galaxy-dev-ServiceOrdering": {"ApiEndpoint": api("service-ordering")},
        "Galaxy-dev-Orchestration": {"ApiEndpoint": api("orchestration")},
        "Galaxy-dev-ProjectManagement": {"ApiEndpoint": api("project-management")},
        "Galaxy-dev-CosmosSimulator": {"ApiEndpoint": api("cosmos")},
        "Galaxy-dev-OsoSimulator": {"ApiEndpoint": api("oso")},
        "Galaxy-dev-CpqSimulator": {
            "ApiEndpoint": api("cpq"),
            "StateTableName": "galaxy-dev-cpq-simulator-state",
        },
        "Galaxy-dev-WebHosting": {
            "StudioUrl": "https://studio.galaxy.example.com",
            "PortalUrl": "https://portal.galaxy.example.com",
        },
    }


def _blocking_http(*args: Any, **kwargs: Any) -> Any:
    """A runtime HTTP seam that fails: ``--dry-run`` must make zero network calls."""
    raise AssertionError("--dry-run must not make a network call")


@pytest.fixture(scope="module")
def demo() -> Any:
    return _load_demo_module()


@pytest.fixture(scope="module")
def document(demo: Any, tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """The ``--dry-run`` JSON document printed by the script CLI (zero network)."""
    tmp = tmp_path_factory.mktemp("wsk-dry-run")
    outputs = tmp / "cdk-outputs.test.json"
    outputs.write_text(json.dumps(_outputs()), encoding="utf-8")
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = demo.main(
            ["--outputs", str(outputs), "--dry-run", "--run-id", "demo1"],
            runtime=demo.Runtime(http=_blocking_http),
        )
    assert code == 0, f"--dry-run exited {code}: {stdout.getvalue()[:200]}"
    return json.loads(stdout.getvalue())


@pytest.fixture(scope="module")
def contracts() -> dict[str, Any]:
    return {
        key: yaml.safe_load(path.read_text(encoding="utf-8"))
        for key, path in CONTRACT_DOCS.items()
    }


def _schema(contracts: dict[str, Any], doc: str, name: str) -> dict[str, Any]:
    """The named component schema from the repository contract document."""
    return contracts[doc]["components"]["schemas"][name]


# ===========================================================================
# Minimal JSON-Schema 2020-12 validator (the keywords the contracts use)
# ===========================================================================

_IGNORED_KEYWORDS = {
    "$id",
    "$comment",
    "description",
    "format",
    "default",
    "readOnly",
    "writeOnly",
    "example",
    "examples",
    "title",
    "deprecated",
    "discriminator",
    "xml",
    "contentEncoding",
    "contentMediaType",
}


class SchemaValidationError(AssertionError):
    """An instance does not satisfy a contract schema."""


def _resolve_pointer(root: Any, pointer: str) -> Any:
    node = root
    for raw in pointer.split("/"):
        segment = raw.replace("~1", "/").replace("~0", "~")
        node = node[segment]
    return node


def _type_matches(instance: Any, expected: str) -> bool:
    if expected == "string":
        return isinstance(instance, str)
    if expected == "integer":
        return isinstance(instance, int) and not isinstance(instance, bool)
    if expected == "number":
        return isinstance(instance, (int, float)) and not isinstance(instance, bool)
    if expected == "boolean":
        return isinstance(instance, bool)
    if expected == "object":
        return isinstance(instance, dict)
    if expected == "array":
        return isinstance(instance, list)
    if expected == "null":
        return instance is None
    raise AssertionError(f"unknown JSON-Schema type {expected!r}")


def _same_json_value(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if isinstance(left, str) and isinstance(right, str):
        return left == right
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _same_json_value(a, b) for a, b in zip(left, right)
        )
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _same_json_value(left[k], right[k]) for k in left
        )
    return left is None and right is None


def _validate(instance: Any, schema: Any, root: Any, path: str = "$") -> None:
    """Validate ``instance`` against ``schema`` (``root`` resolves ``$ref``s)."""
    if schema is True:
        return
    if schema is False:
        raise SchemaValidationError(f"{path}: schema forbids any value")
    if not isinstance(schema, dict):
        raise TypeError(f"{path}: schema is not an object: {schema!r}")

    if "$ref" in schema:
        reference = schema["$ref"]
        if not reference.startswith("#/"):
            raise AssertionError(
                f"{path}: only internal $refs are supported: {reference}"
            )
        _validate(instance, _resolve_pointer(root, reference[2:]), root, path)
        return

    unknown = set(schema) - _IGNORED_KEYWORDS - _handled_keywords()
    if unknown:
        raise AssertionError(
            f"{path}: unhandled JSON-Schema keyword(s): {sorted(unknown)}"
        )

    if "type" in schema:
        expected = schema["type"]
        options = expected if isinstance(expected, list) else [expected]
        if not any(_type_matches(instance, option) for option in options):
            raise SchemaValidationError(
                f"{path}: expected type {expected!r}, got {type(instance).__name__} "
                f"({instance!r})"
            )

    if "const" in schema and not _same_json_value(instance, schema["const"]):
        raise SchemaValidationError(
            f"{path}: expected const {schema['const']!r}, got {instance!r}"
        )

    if "enum" in schema and not any(
        _same_json_value(instance, option) for option in schema["enum"]
    ):
        raise SchemaValidationError(
            f"{path}: {instance!r} is not one of {schema['enum']!r}"
        )

    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < schema["minLength"]:
            raise SchemaValidationError(f"{path}: shorter than {schema['minLength']}")
        if "maxLength" in schema and len(instance) > schema["maxLength"]:
            raise SchemaValidationError(f"{path}: longer than {schema['maxLength']}")
        if "pattern" in schema and re.search(schema["pattern"], instance) is None:
            raise SchemaValidationError(
                f"{path}: {instance!r} does not match {schema['pattern']!r}"
            )

    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            raise SchemaValidationError(
                f"{path}: {instance} < minimum {schema['minimum']}"
            )
        if "maximum" in schema and instance > schema["maximum"]:
            raise SchemaValidationError(
                f"{path}: {instance} > maximum {schema['maximum']}"
            )
        if "exclusiveMinimum" in schema and instance <= schema["exclusiveMinimum"]:
            raise SchemaValidationError(
                f"{path}: {instance} <= exclusiveMinimum {schema['exclusiveMinimum']}"
            )
        if "exclusiveMaximum" in schema and instance >= schema["exclusiveMaximum"]:
            raise SchemaValidationError(
                f"{path}: {instance} >= exclusiveMaximum {schema['exclusiveMaximum']}"
            )
        if "multipleOf" in schema:
            quotient = instance / schema["multipleOf"]
            if not math.isclose(quotient, round(quotient), rel_tol=0.0, abs_tol=1e-9):
                raise SchemaValidationError(
                    f"{path}: {instance} is not a multiple of {schema['multipleOf']}"
                )

    if isinstance(instance, list):
        if "minItems" in schema and len(instance) < schema["minItems"]:
            raise SchemaValidationError(
                f"{path}: fewer than {schema['minItems']} items"
            )
        if "maxItems" in schema and len(instance) > schema["maxItems"]:
            raise SchemaValidationError(f"{path}: more than {schema['maxItems']} items")
        if schema.get("uniqueItems") and len(
            {json.dumps(item, sort_keys=True) for item in instance}
        ) != len(instance):
            raise SchemaValidationError(f"{path}: items are not unique")
        items = schema.get("items")
        if isinstance(items, dict):
            for index, item in enumerate(instance):
                _validate(item, items, root, f"{path}[{index}]")
        elif isinstance(items, list):
            for index, item_schema in enumerate(items[: len(instance)]):
                _validate(instance[index], item_schema, root, f"{path}[{index}]")

    if isinstance(instance, dict):
        if "minProperties" in schema and len(instance) < schema["minProperties"]:
            raise SchemaValidationError(
                f"{path}: fewer than {schema['minProperties']} properties"
            )
        if "maxProperties" in schema and len(instance) > schema["maxProperties"]:
            raise SchemaValidationError(
                f"{path}: more than {schema['maxProperties']} properties"
            )

        for key in schema.get("required", []):
            if key not in instance:
                raise SchemaValidationError(
                    f"{path}: missing required property {key!r}"
                )

        properties = schema.get("properties", {})
        pattern_properties = schema.get("patternProperties", {})
        additional = schema.get("additionalProperties", True)

        if "propertyNames" in schema:
            for key in instance:
                _validate(
                    key, schema["propertyNames"], root, f"{path}:propertyName({key!r})"
                )

        for key, value in instance.items():
            child = f"{path}.{key}"
            matched = False
            if key in properties:
                matched = True
                _validate(value, properties[key], root, child)
            for pattern, sub_schema in pattern_properties.items():
                if re.search(pattern, key) is not None:
                    matched = True
                    _validate(value, sub_schema, root, child)
            if matched:
                continue
            if additional is False:
                raise SchemaValidationError(
                    f"{path}: unexpected property {key!r} (closed payload)"
                )
            if isinstance(additional, dict):
                _validate(value, additional, root, child)

    if "allOf" in schema:
        for index, sub_schema in enumerate(schema["allOf"]):
            _validate(instance, sub_schema, root, f"{path}<allOf[{index}]>")

    if "anyOf" in schema:
        errors = []
        for sub_schema in schema["anyOf"]:
            try:
                _validate(instance, sub_schema, root, path)
                return
            except SchemaValidationError as exc:
                errors.append(str(exc))
        raise SchemaValidationError(
            f"{path}: no anyOf branch matched ({errors[0] if errors else ''})"
        )

    if "oneOf" in schema:
        matched = 0
        for sub_schema in schema["oneOf"]:
            try:
                _validate(instance, sub_schema, root, path)
                matched += 1
            except SchemaValidationError:
                continue
        if matched != 1:
            raise SchemaValidationError(
                f"{path}: expected exactly one oneOf branch to match, {matched} matched"
            )

    if "not" in schema:
        try:
            _validate(instance, schema["not"], root, path)
        except SchemaValidationError:
            pass
        else:
            raise SchemaValidationError(f"{path}: matched the forbidden 'not' schema")


def _handled_keywords() -> set:
    return {
        "$ref",
        "type",
        "const",
        "enum",
        "minLength",
        "maxLength",
        "pattern",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minItems",
        "maxItems",
        "uniqueItems",
        "items",
        "minProperties",
        "maxProperties",
        "required",
        "properties",
        "patternProperties",
        "additionalProperties",
        "propertyNames",
        "allOf",
        "anyOf",
        "oneOf",
        "not",
    }


def _assert_valid(
    contracts: dict[str, Any], doc: str, name: str, instance: Any, label: str
) -> None:
    """Validate ``instance`` against ``doc``'s named schema; readable failure."""
    root = contracts[doc]
    schema = _schema(contracts, doc, name)
    try:
        _validate(instance, schema, root)
    except SchemaValidationError as exc:
        raise AssertionError(f"{label} violates {doc}:{name}: {exc}") from None


# ===========================================================================
# Dry-run document
# ===========================================================================


def test_walking_skeleton_demo__dry_run_preview__keeps_site_id_null_on_every_non_fan_out_item(
    demo: Any, contracts: dict[str, Any], document: dict[str, Any]
) -> None:
    """The dry-run preview assertion is unchanged: every non-fan-out preview
    item (steps ``pilot-check``, ``cosmos-activate``, ``oso-activate`` and
    ``service-live`` with a sample naming only ``site-a``) reports ``siteId``
    null. The script's own ``_assert_plan_preview`` passes such a preview and
    fails one carrying a site; the preview response and the requested sample
    still validate against the consumed service-catalog contract."""
    _assert_valid(
        contracts,
        "service-catalog",
        "DryRunRequest",
        document["patternDryRun"],
        "patternDryRun",
    )
    assert [site["id"] for site in document["patternDryRun"]["sampleOrderItem"]["sites"]] == [
        "site-a",
        "site-b",
        "site-c",
    ]

    retry = {
        "maxAttempts": 1,
        "initialInterval": "PT1S",
        "backoffCoefficient": 1.0,
        "maxInterval": "PT1S",
    }
    edges = {
        "pilot-check": [],
        "cosmos-activate": ["pilot-check"],
        "oso-activate": ["pilot-check"],
        "service-live": ["oso-activate"],
    }
    modes = {
        "pilot-check": "sync",
        "cosmos-activate": "callback",
        "oso-activate": "callback",
        "service-live": "sync",
    }
    items = [
        {
            "itemId": step,
            "stepId": step,
            "kind": "callSystem",
            "siteId": None,
            "role": "execute",
            "compensates": None,
            "dependsOn": edges[step],
            "ponr": step == "service-live",
            "timeout": "PT30M",
            "retryPolicy": retry,
            "system": "oso" if step == "oso-activate" else "cosmos",
            "operation": "activateWork" if step.endswith("activate") else "listWork",
            "completionMode": modes[step],
        }
        for step in ("pilot-check", "cosmos-activate", "oso-activate", "service-live")
    ]
    preview = {
        "patternVersionId": "7f1c2d3e-0000-4000-8000-000000000001",
        "contentSha256": "a" * 64,
        "dslVersion": "1.0",
        "itemCount": 4,
        "items": items,
        "dryRunValidated": True,
    }
    _assert_valid(contracts, "service-catalog", "PlanPreview", preview, "plan preview")

    demo.CHECKS.clear()
    demo._assert_plan_preview(preview)
    assert demo.CHECKS
    assert all(entry["ok"] for entry in demo.CHECKS)
    assert any(
        entry["name"] == "fulfillment pattern dry run siteId null" and entry["ok"]
        for entry in demo.CHECKS
    )

    # The assertion is not vacuous: a preview carrying a site fails.
    with_site = copy.deepcopy(preview)
    with_site["items"][0]["siteId"] = "site-a"
    with pytest.raises(demo.DemoFailed):
        demo._assert_plan_preview(with_site)
    assert any(
        entry["name"] == "fulfillment pattern dry run siteId null"
        and entry["ok"] is False
        for entry in demo.CHECKS
    )


def test_walking_skeleton_demo__dry_run__exits_0_with_zero_network_and_planned_keys(
    document: dict[str, Any],
) -> None:
    """``--dry-run`` prints one valid JSON document and makes no network call."""
    assert document["dryRun"] is True
    assert document["runId"] == "demo1"
    assert document["timeoutSeconds"] == 480.0
    assert document["holdDeadLetter"] is False
    assert document["holdTimeoutSeconds"] == 120.0

    planned = set(document) - {
        "dryRun",
        "runId",
        "timeoutSeconds",
        "holdDeadLetter",
        "holdTimeoutSeconds",
    }
    assert planned == {
        "integrationSystems",
        "mappings",
        "productSpecification",
        "productSpecificationDraft",
        "serviceSpecification",
        "fulfillmentPattern",
        "patternDryRun",
        "decompositionRule",
        "cpqScenario",
        "cpqSubmissions",
        "cpqTemplateAlignment",
        "probeProductOrder",
        "seededEvent",
    }


# ===========================================================================
# Integration hub: registry entries and mappings
# ===========================================================================


def test_walking_skeleton_demo__contract__integration_systems_match_integration_hub_create(
    contracts: dict[str, Any], document: dict[str, Any]
) -> None:
    """The two entry bodies validate against ``IntegrationSystemCreate``."""
    entries = document["integrationSystems"]
    assert [entry["id"] for entry in entries] == ["cosmos", "oso"]
    for entry in entries:
        _assert_valid(
            contracts,
            "integration-hub",
            "IntegrationSystemCreate",
            entry,
            f"integrationSystems[{entry['id']}]",
        )
        assert entry["kind"] == "fulfillment"
        assert entry["mode"] == "simulator"
        assert entry["baseUrl"].startswith("https://")
        assert entry["baseUrl"].endswith(".execute-api.us-east-2.amazonaws.com")

        assert entry["auth"]["type"] == "api-key"
        assert entry["auth"]["headerName"] == "X-Api-Key"
        assert entry["callback"]["mode"] == "webhook"
        assert entry["callback"]["verification"] == "hmac-sha256"
        assert entry["auth"]["secretArn"].endswith(
            f"galaxy/dev/integration-hub/registry/{entry['id']}/api-key"
        )
        assert entry["callback"]["secretArn"].endswith(
            f"galaxy/dev/integration-hub/registry/{entry['id']}/callback-hmac"
        )

        operations = {operation["name"]: operation for operation in entry["operations"]}
        assert set(operations) == {
            "activateWork",
            "getWorkStatus",
            "cancelWork",
            "listWork",
        }

        activate = operations["activateWork"]
        assert activate["completion"] == "callback"
        assert activate["transport"] == "rest"
        assert activate["method"] == "POST"
        assert activate["requestMapping"] == f"{entry['id']}-activate-req"
        assert activate["responseMapping"] == f"{entry['id']}-activate-resp"
        assert activate["status"]["responseMapping"] == f"{entry['id']}-activate-status"

        assert operations["getWorkStatus"]["completion"] == "sync"
        assert (
            operations["getWorkStatus"]["responseMapping"]
            == f"{entry['id']}-getwork-resp"
        )
        assert operations["cancelWork"]["completion"] == "sync"
        assert operations["cancelWork"]["requestMapping"] == f"{entry['id']}-cancel-req"
        assert operations["cancelWork"]["path"] == (
            "/v1/workOrderCancellations"
            if entry["id"] == "cosmos"
            else "/v1/provisioningJobCancellations"
        )
        assert operations["listWork"]["queryParams"] == {"siteRef": "siteId"}
        assert operations["listWork"]["requestMapping"] == f"{entry['id']}-listwork-req"

    cosmos = entries[0]
    assert cosmos["operations"][0]["externalRefPath"] == "$.workOrderId"
    assert cosmos["operations"][0]["status"]["path"] == "/v1/workOrders/{id}"
    assert cosmos["operations"][1]["path"] == "/v1/workOrders/{id}"
    oso = entries[1]
    assert oso["operations"][0]["externalRefPath"] == "$.provisioningJobId"
    assert oso["operations"][0]["status"]["path"] == "/v1/provisioningJobs/{id}"
    assert oso["operations"][1]["path"] == "/v1/provisioningJobs/{id}"


def test_walking_skeleton_demo__contract__pattern_passes_the_service_catalog_checks(
    document: dict[str, Any],
) -> None:
    """The pattern and rule condition pass the real fulfillment-DSL validation."""
    from galaxy_fulfillment_dsl.conditions import parse_condition
    from service_catalog.known_systems import ConfigKnownSystems
    from service_catalog.patterns import _validated

    pattern = document["fulfillmentPattern"]
    _validated(pattern["steps"], pattern["dslVersion"], ConfigKnownSystems.from_env({}))
    declared = {
        item["name"]: item["valueType"]
        for item in document["productSpecification"]["characteristics"]
    }
    assert parse_condition(document["decompositionRule"]["condition"], declared)


def test_walking_skeleton_demo__contract__twelve_mappings_match_integration_hub_mapping_create(
    contracts: dict[str, Any], document: dict[str, Any]
) -> None:
    """The 12 mapping bodies validate against ``MappingCreate`` (6 per system, active)."""
    mappings = document["mappings"]
    assert len(mappings) == 12
    assert {mapping["id"] for mapping in mappings} == EXPECTED_MAPPING_IDS
    assert {mapping["systemId"] for mapping in mappings} == {"cosmos", "oso"}

    for mapping in mappings:
        _assert_valid(
            contracts,
            "integration-hub",
            "MappingCreate",
            mapping,
            f"mappings[{mapping['id']}]",
        )
        assert mapping["status"] == "active"
        assert mapping["systemId"] in mapping["id"]
        assert mapping["direction"] in {"request", "response"}
        assert mapping["expression"].strip()

        # The drift path sends {expression, description} to /mapping/{id}/versions.
        version_body = {
            "expression": mapping["expression"],
            "description": mapping["description"],
        }
        _assert_valid(
            contracts,
            "integration-hub",
            "MappingVersionCreate",
            version_body,
            f"mappings[{mapping['id']}] version",
        )

    by_id = {mapping["id"]: mapping for mapping in mappings}
    assert by_id["cosmos-activate-req"]["direction"] == "request"
    assert "ott-security-activation" in by_id["cosmos-activate-req"]["expression"]
    assert "orderItemRef" in by_id["cosmos-activate-req"]["expression"]
    assert "siteRef" in by_id["cosmos-activate-req"]["expression"]
    assert by_id["oso-activate-req"]["direction"] == "request"
    assert "dia-activation" in by_id["oso-activate-req"]["expression"]
    assert by_id["cosmos-activate-resp"]["direction"] == "response"
    assert "workOrderId" in by_id["cosmos-activate-resp"]["expression"]
    assert by_id["oso-activate-resp"]["direction"] == "response"
    assert "provisioningJobId" in by_id["oso-activate-resp"]["expression"]
    assert "workOrderId" in by_id["cosmos-cancel-req"]["expression"]
    assert "provisioningJobId" in by_id["oso-cancel-req"]["expression"]
    assert by_id["cosmos-activate-status"]["direction"] == "response"
    assert "'completed'" in by_id["cosmos-activate-status"]["expression"]
    assert "'failed'" in by_id["cosmos-activate-status"]["expression"]
    assert "'pending'" in by_id["cosmos-activate-status"]["expression"]
    assert (
        by_id["oso-activate-status"]["expression"]
        == by_id["cosmos-activate-status"]["expression"]
    )
    assert by_id["cosmos-listwork-req"]["expression"] == "null"
    assert by_id["oso-listwork-req"]["expression"] == "null"
    # The activateWork status mapping maps the vendor failed state to failed (C-1).
    assert "= 'failed' ? 'failed'" in by_id["cosmos-activate-status"]["expression"]
    assert (
        "= 'completed' ? 'completed'" in by_id["cosmos-activate-status"]["expression"]
    )

    # Activation body shape (POST /mapping/{id}/activate).
    _assert_valid(
        contracts,
        "integration-hub",
        "MappingActivate",
        {},
        "mapping activate body",
    )


# ===========================================================================
# Act 1: product spec, CFS, pattern, rule, dry-run request
# ===========================================================================


def test_walking_skeleton_demo__contract__product_specification_matches_product_catalog_create(
    contracts: dict[str, Any], document: dict[str, Any]
) -> None:
    """Both product-specification bodies validate against ``ProductSpecificationCreate``."""
    for key in ("productSpecification", "productSpecificationDraft"):
        body = document[key]
        _assert_valid(
            contracts, "product-catalog", "ProductSpecificationCreate", body, key
        )
        assert body["archetype"] == "pure-service"
        assert set(body) == {
            "archetype",
            "modifiers",
            "name",
            "description",
            "familyName",
            "characteristics",
        }
        # lifecycleStatus is never sent on create (the PATCH drives transitions).
        assert "lifecycleStatus" not in body
        assert "demo1" in body["name"]
        assert "demo1" in body["familyName"]
        assert ("draft" in body["name"].lower()) is (key == "productSpecificationDraft")

        modifiers = {modifier["modifier"]: modifier for modifier in body["modifiers"]}
        assert set(modifiers) == {"billingModel", "quantitySeat", "highAvailability"}
        assert modifiers["billingModel"]["value"] == "flatRecurring"
        assert modifiers["highAvailability"]["value"] == "no"
        assert modifiers["quantitySeat"]["minimum"] == 1
        assert modifiers["quantitySeat"]["maximum"] == 50

        characteristics = {item["name"]: item for item in body["characteristics"]}
        assert set(characteristics) == {"bandwidthMbps", "vendor", "country"}
        bandwidth = characteristics["bandwidthMbps"]
        assert bandwidth["valueType"] == "integer"
        assert bandwidth["required"] is True
        assert bandwidth["constraints"] == {"minValue": 10, "maxValue": 1000}
        assert characteristics["vendor"]["valueType"] == "string"
        assert characteristics["country"]["valueType"] == "string"

    assert (
        document["productSpecification"]["name"]
        != document["productSpecificationDraft"]["name"]
    )
    assert (
        document["productSpecification"]["familyName"]
        != (document["productSpecificationDraft"]["familyName"])
    )


def test_walking_skeleton_demo__contract__service_specification_matches_service_catalog_create(
    contracts: dict[str, Any], document: dict[str, Any]
) -> None:
    body = document["serviceSpecification"]
    _assert_valid(
        contracts,
        "service-catalog",
        "ServiceSpecificationCreate",
        body,
        "serviceSpecification",
    )
    assert body["serviceRole"] == "CFS"
    assert "demo1" in body["name"]
    characteristics = {item["name"] for item in body["characteristics"]}
    assert characteristics == {"bandwidthMbps", "vendor", "country"}


def _step_by_id(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {step["id"]: step for step in document["fulfillmentPattern"]["steps"]}


def test_walking_skeleton_demo__contract__fulfillment_pattern_is_call_system_only_and_dsl_valid(
    contracts: dict[str, Any], document: dict[str, Any]
) -> None:
    """The pattern validates against ``FulfillmentPatternCreate``/``Step`` and the DSL validator."""
    pattern = document["fulfillmentPattern"]
    _assert_valid(
        contracts,
        "service-catalog",
        "FulfillmentPatternCreate",
        pattern,
        "fulfillmentPattern",
    )
    assert pattern["dslVersion"] == "1.0"
    assert UUID_RE.match(pattern["serviceSpecification"]["id"])

    steps = pattern["steps"]
    assert [step["id"] for step in steps] == [
        "pilot-check",
        "cosmos-activate",
        "oso-activate",
        "service-live",
    ]
    for index, step in enumerate(steps):
        _assert_valid(
            contracts, "service-catalog", "Step", step, f"steps[{index}] {step['id']}"
        )
        assert step["kind"] == "callSystem"
        assert step["kind"] not in NON_CALL_SYSTEM_KINDS

    by_id = _step_by_id(document)
    assert by_id["pilot-check"]["system"] == "cosmos"
    assert by_id["pilot-check"]["operation"] == "listWork"
    assert by_id["pilot-check"]["completionMode"] == "sync"
    assert by_id["pilot-check"]["retryPolicy"] == {
        "maxAttempts": 1,
        "initialInterval": "PT1S",
        "backoffCoefficient": 1.0,
        "maxInterval": "PT1S",
    }
    assert by_id["pilot-check"]["dependsOn"] == []
    assert by_id["pilot-check"]["timeout"] == "PT30M"
    assert by_id["pilot-check"].get("ponr") is False

    for step_id, system in (("cosmos-activate", "cosmos"), ("oso-activate", "oso")):
        step = by_id[step_id]
        assert step["system"] == system
        assert step["operation"] == "activateWork"
        assert step["completionMode"] == "callback"
        assert step["pollInterval"] == "PT5S"
        assert step["jeopardyAfter"] == "PT18S"
        assert step["timeout"] == "PT30M"
        assert step["dependsOn"] == ["pilot-check"]
        assert step["retryPolicy"] == {
            "maxAttempts": 2,
            "initialInterval": "PT5S",
            "backoffCoefficient": 2.0,
            "maxInterval": "PT10S",
        }
        assert step.get("ponr") is False

    assert by_id["service-live"]["name"] == "Service live"
    assert by_id["service-live"]["system"] == "cosmos"
    assert by_id["service-live"]["operation"] == "listWork"
    assert by_id["service-live"]["completionMode"] == "sync"
    # service-live depends on oso-activate ONLY, making cosmos-activate a leaf (C-4).
    assert by_id["service-live"]["dependsOn"] == ["oso-activate"]
    assert by_id["service-live"]["ponr"] is True
    assert [step["id"] for step in steps if step.get("ponr") is True] == [
        "service-live"
    ]

    # The delivered DSL validator accepts the pattern with zero issues.
    from galaxy_fulfillment_dsl.validate import validate

    envelope = {"dslVersion": pattern["dslVersion"], "steps": pattern["steps"]}
    issues = validate(envelope, lambda system: system in {"cosmos", "oso"})
    assert issues == [], (
        f"DSL validator issues: {[issue.to_dict() for issue in issues]}"
    )

    # Mutation check (proves the validator call is not vacuous): a fanOut step
    # without its required field is rejected by the same call.
    broken = json.loads(json.dumps(envelope))
    broken["steps"][0]["kind"] = "fanOut"
    assert validate(broken, lambda system: system in {"cosmos", "oso"}) != []


def test_walking_skeleton_demo__contract__decomposition_rule_is_per_site_between_100_1000(
    contracts: dict[str, Any], document: dict[str, Any]
) -> None:
    rule = document["decompositionRule"]
    _assert_valid(
        contracts,
        "service-catalog",
        "DecompositionRuleCreate",
        rule,
        "decompositionRule",
    )
    assert UUID_RE.match(rule["productSpecificationVersionId"])
    assert rule["condition"] == [
        {
            "characteristic": "bandwidthMbps",
            "op": "between",
            "value": {"min": 100, "max": 1000},
        }
    ]
    assert len(rule["targets"]) == 1
    target = rule["targets"][0]
    assert target["serviceRole"] == "CFS"
    assert target["multiplicity"] == "perSite"
    assert UUID_RE.match(target["serviceSpecificationId"])
    assert (
        target["serviceSpecificationId"]
        == document["fulfillmentPattern"]["serviceSpecification"]["id"]
    )
    assert target["characteristicMappings"] == [
        {"from": "bandwidthMbps", "to": "bandwidthMbps"},
        {"from": "vendor", "to": "vendor"},
        {"from": "country", "to": "country"},
    ]
    assert (
        rule["productSpecificationVersionId"]
        == document["patternDryRun"]["sampleOrderItem"]["productSpecificationVersionId"]
    )


def test_walking_skeleton_demo__contract__pattern_dry_run_request_matches_dry_run_request_schema(
    contracts: dict[str, Any], document: dict[str, Any]
) -> None:
    body = document["patternDryRun"]
    _assert_valid(contracts, "service-catalog", "DryRunRequest", body, "patternDryRun")
    sample = body["sampleOrderItem"]
    assert UUID_RE.match(sample["productSpecificationVersionId"])
    assert sample["characteristics"] == {"bandwidthMbps": 1000}
    assert [site["id"] for site in sample["sites"]] == ["site-a", "site-b", "site-c"]


# ===========================================================================
# Act 2 / probe: CPQ submissions, template alignment, TMF622 probe order
# ===========================================================================


def test_walking_skeleton_demo__contract__cpq_submissions_and_template_alignment(
    document: dict[str, Any],
) -> None:
    assert document["cpqScenario"] == {"scenario": "happy"}
    submissions = document["cpqSubmissions"]
    main = submissions["main"]
    duplicate = submissions["duplicate"]
    refusal = submissions["draftRefusal"]
    assert main["channel"] == "sync"
    assert main == duplicate  # the duplicate replays the same target identity
    assert main["externalId"] == "wsk-demo1-main"
    assert main["idempotencyKey"] == "wsk-key-demo1-main"
    assert refusal["externalId"] == "wsk-demo1-draft-refusal"
    assert refusal["idempotencyKey"] == "wsk-key-demo1-draft-refusal"
    assert main["externalId"] != refusal["externalId"]
    assert main["idempotencyKey"] != refusal["idempotencyKey"]

    alignment = document["cpqTemplateAlignment"]
    assert alignment["key"] == {"pk": "TEMPLATE#tpl-ott-dia-3site", "sk": "TEMPLATE"}
    expression = alignment["updateExpression"]
    assert expression.startswith("SET ")
    assert (
        "productOrder.productOrderItem[0].product.productSpecification.id = :vid"
        in expression
    )
    assert "productOrder.relatedParty[0].partyOrPartyRole.id = :cid" in expression
    # Exactly two SET paths (V-4): no other attribute is written.
    set_clauses = expression[len("SET ") :].split(",")
    assert len(set_clauses) == 2
    assert set(alignment["paths"]) == {
        "productOrder.productOrderItem[0].product.productSpecification.id",
        "productOrder.relatedParty[0].partyOrPartyRole.id",
    }
    assert (
        alignment["paths"]["productOrder.relatedParty[0].partyOrPartyRole.id"]
        == "customer-a"
    )
    assert UUID_RE.match(
        alignment["paths"][
            "productOrder.productOrderItem[0].product.productSpecification.id"
        ]
    )


def test_walking_skeleton_demo__contract__probe_product_order_matches_product_ordering_create(
    contracts: dict[str, Any], document: dict[str, Any]
) -> None:
    body = document["probeProductOrder"]
    _assert_valid(
        contracts, "product-ordering", "ProductOrderCreate", body, "probeProductOrder"
    )
    assert body["@type"] == "ProductOrder"
    assert body["externalId"] == [
        {
            "@type": "ExternalIdentifier",
            "owner": "walking-skeleton-demo",
            "externalIdentifierType": "ProductOrder",
            "id": "wsk-probe-demo1",
        }
    ]
    assert len(body["productOrderItem"]) == 1
    item = body["productOrderItem"][0]
    assert item["id"] == "1"
    assert item["action"] == "add"
    product = item["product"]
    assert product["@type"] == "Product"
    spec_ref = product["productSpecification"]
    assert spec_ref["@type"] == "ProductSpecificationRef"
    assert UUID_RE.match(spec_ref["id"])
    assert spec_ref["version"] == "1"
    assert product["productCharacteristic"] == [
        {"name": "bandwidthMbps", "valueType": "integer", "value": 500}
    ]
    assert body["place"] == [
        {
            "@type": "GeographicSite",
            "name": "Probe site",
            "code": "site-probe",
            "status": "active",
        }
    ]
    assert body["relatedParty"][0]["role"] == "customer"
    assert body["relatedParty"][0]["partyOrPartyRole"]["id"] == "customer-a"
    assert body["requestedCompletionDate"] == "2027-01-20T00:00:00Z"
    assert re.match(
        r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$", body["requestedCompletionDate"]
    )


def test_walking_skeleton_demo__contract__draft_refusal_error_matches_tmf_error(
    contracts: dict[str, Any], document: dict[str, Any]
) -> None:
    """The draft-reference refusal is the TMF ``Error`` shape the script asserts."""
    # The script's pinned expectation (source assertion) and the TMF body shape
    # the delivered product-ordering API returns for a draft specification.
    source = SCRIPT_PATH.read_text(encoding="utf-8")
    assert "in state 'draft'" in source
    assert 'str(code) == "400" and reason == "InvalidInput"' in source

    refusal = {
        "code": "400",
        "reason": "InvalidInput",
        "message": (
            "product specification 6f0c7a4e-1d2b-4c3d-8e9f-0a1b2c3d4e5f is in state "
            "'draft' and cannot be ordered"
        ),
    }
    _assert_valid(
        contracts, "product-ordering", "Error", refusal, "draft refusal error"
    )
    assert refusal["code"] == "400"
    assert refusal["reason"] == "InvalidInput"
    assert "in state 'draft'" in refusal["message"]


def test_walking_skeleton_demo__contract__hub_listener_body_matches_hub_create(
    contracts: dict[str, Any], demo: Any
) -> None:
    """The ``POST /hub`` registration body satisfies ``HubCreate`` (design D8)."""
    body = {
        "callback": demo.HUB_LISTENER_CALLBACK,
        "query": demo.HUB_LISTENER_QUERY,
    }
    _assert_valid(contracts, "event-hub", "HubCreate", body, "hub listener body")
    assert body["callback"] == "sqs:walking-skeleton-demo"
    assert body["callback"].startswith("sqs:")
    consumer_id = body["callback"].split(":", 1)[1]
    hub_schema = _schema(contracts, "event-hub", "Hub")
    assert re.match(hub_schema["properties"]["consumerId"]["pattern"], consumer_id)
    assert body["query"] == "component=orchestration"
    assert re.match(r"^[a-z]+=[^&=]+$", body["query"])


# ===========================================================================
# Seeded dead-letter event and dead-letter / redrive shapes
# ===========================================================================


def _walk_secret_shaped(node: Any, path: str = "$") -> list[str]:
    """Keys or scalar values matching the secret-shaped patterns (V-6)."""
    hits: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if SECRET_SHAPE_RE.search(str(key)):
                hits.append(f"{path}.{key}: key is secret-shaped")
            hits.extend(_walk_secret_shaped(value, f"{path}.{key}"))
    elif isinstance(node, list):
        for index, item in enumerate(node):
            hits.extend(_walk_secret_shaped(item, f"{path}[{index}]"))
    elif isinstance(node, str) and SECRET_SHAPE_RE.search(node):
        hits.append(f"{path}: {node[:60]!r}")
    return hits


def test_walking_skeleton_demo__contract__seeded_event_matches_asyncapi_envelope_and_carries_no_secret(
    contracts: dict[str, Any], document: dict[str, Any]
) -> None:
    """The seeded EventBridge message wraps a valid CloudEvents envelope, ids/states only."""
    seeded = document["seededEvent"]
    assert set(seeded) == {
        "version",
        "id",
        "detail-type",
        "source",
        "time",
        "region",
        "resources",
        "detail",
    }
    assert seeded["version"] == "0"
    assert seeded["detail-type"] == "galaxy.orchestration.PlanItemFalloutEvent"
    assert seeded["source"] == "urn:galaxy:orchestration"
    assert seeded["region"] == "us-east-2"
    assert seeded["resources"] == []
    assert UUID_RE.match(seeded["id"])

    envelope = seeded["detail"]
    _assert_valid(
        contracts,
        "event-hub-asyncapi",
        "CloudEventsEnvelope",
        envelope,
        "seededEvent.detail",
    )
    assert envelope["specversion"] == "1.0"
    assert envelope["datacontenttype"] == "application/json"
    assert envelope["type"] == "galaxy.orchestration.PlanItemFalloutEvent"
    assert envelope["source"] == "urn:galaxy:orchestration"
    assert envelope["type"] == seeded["detail-type"]
    assert envelope["id"] == seeded["id"]
    assert envelope["correlationid"]
    assert envelope["orderid"]
    assert envelope["subject"]
    assert envelope["time"] == seeded["time"]
    assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$", envelope["time"])

    data = envelope["data"]
    assert data["eventId"] == envelope["id"]
    assert data["correlationId"] == envelope["correlationid"]
    assert data["eventType"] == "PlanItemFalloutEvent"
    assert data["eventTime"] == envelope["time"]
    event = data["event"]
    assert event["planItem"]["state"] == "fallout"
    assert event["planItem"]["productOrderId"] == envelope["orderid"]
    assert event["planItem"]["stepId"] == "cosmos-activate"
    assert event["planItem"]["siteId"] == "site-c"
    assert event["falloutTask"]["state"] == "open"
    assert event["falloutTask"]["failureReason"] == "polling reported failure"

    # V-6: no secret-shaped key or value anywhere in the seeded body.
    assert _walk_secret_shaped(seeded) == []


def test_walking_skeleton_demo__contract__dead_letter_and_redrive_responses_match_event_hub(
    contracts: dict[str, Any], document: dict[str, Any]
) -> None:
    """``DeadLetterMessage`` / ``DeadLetterCollection`` / ``RedriveResult`` shapes validate."""
    seeded = document["seededEvent"]
    message = {
        "id": "seeded-sqs-message-1",
        "@type": "DeadLetterMessage",
        "consumerId": "walking-skeleton-demo",
        "messageId": "seeded-sqs-message-1",
        "approximateReceiveCount": 5,
        "approximateFirstReceiveTimestamp": "2027-01-01T12:00:00Z",
        "body": seeded,
    }
    _assert_valid(
        contracts, "event-hub", "DeadLetterMessage", message, "dead letter message"
    )
    _assert_valid(
        contracts,
        "event-hub",
        "DeadLetterCollection",
        [message],
        "dead letter collection",
    )
    assert (
        message["body"]["detail"]["type"] == "galaxy.orchestration.PlanItemFalloutEvent"
    )
    assert message["body"]["detail"]["orderid"] == seeded["detail"]["orderid"]
    assert (
        message["body"]["detail"]["data"]["eventId"]
        == seeded["detail"]["data"]["eventId"]
    )

    redrive = {
        "messageId": message["messageId"],
        "consumerId": message["consumerId"],
        "eventId": seeded["detail"]["data"]["eventId"],
        "redrivenAt": "2027-01-01T12:05:00Z",
    }
    _assert_valid(contracts, "event-hub", "RedriveResult", redrive, "redrive result")
    assert redrive["messageId"] == message["messageId"]
    assert redrive["consumerId"] == "walking-skeleton-demo"
    assert redrive["eventId"] == seeded["detail"]["id"]

    # A redrive result without an eventId is contract-valid too (eventId nullable).
    _assert_valid(
        contracts,
        "event-hub",
        "RedriveResult",
        {
            "messageId": "m-1",
            "consumerId": "walking-skeleton-demo",
            "redrivenAt": "2027-01-01T12:05:00Z",
        },
        "redrive result without eventId",
    )

    # The 404 NotFound redrive body the view/script expects (event-hub -> identity-access Error).
    not_found = {
        "code": "404",
        "reason": "NotFound",
        "message": "Dead-lettered message not found",
    }
    _assert_valid(
        contracts, "identity-access", "Error", not_found, "dead letter not found"
    )
    assert not_found["reason"] == "NotFound"
    assert not_found["message"] == "Dead-lettered message not found"
