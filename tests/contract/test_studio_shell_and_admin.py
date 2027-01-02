"""Contract tests: the requests the hardened Studio admin screens build and the
shapes they parse (task 5.1 of harden-studio-shell-and-admin).

The Studio screens (Role definitions, Model registry, Audit trail) talk to the
delivered ``identity-access`` and ``model-registry`` contracts unchanged. This
module proves, against the repository contracts themselves (every schema and
parameter is resolved from ``contracts/openapi/*.yaml``; no inline copies):

* the six Studio-built command bodies validate against ``RoleCreate``,
  ``RoleUpdate``, ``ModelProfileCreate``, ``ModelProfileUpdate``,
  ``AgentModelBindingCreate`` and ``AgentModelBindingUpdate`` (and never carry
  ``isSystem``, ``id``, ``href``, ``name`` on a profile update or ``state``);
* the eight command operations declare and accept the required
  ``Idempotency-Key`` header, while ``POST /modelProfile/{id}/test`` declares no
  key and accepts no body (sent with and without a key, always 200);
* the three PATCH operations declare and accept
  ``application/merge-patch+json`` only;
* the Studio query mapping (``limit=200``; audit ``actor``/``action`` trimmed,
  ``outcome`` enum, ``createdFrom``/``createdTo`` UTC ISO 8601, empty fields
  omitted) validates against the contract parameters and is accepted by the
  handler; invalid enum/date values are the server's TMF 400;
* the TMF ``Error`` shape (``code``, ``reason``, ``message``, ``status``) is
  rendered on every refusal and the correlation id comes from the
  ``X-Correlation-Id`` response header (echoed from the request);
* every resource shape Studio parses (``Role``, ``AuditEntry``, ``ModelProfile``,
  ``ModelProfileTestResult``, ``AgentModelBinding``, ``RegistryAuditEntry``,
  ``ModelProfileResolution`` and their collections) validates against its
  contract schema;
* the Studio-consumed contracts are byte-unchanged (pinned SHA-256 digests)
  and this change adds no contract or AsyncAPI delta relative to the branch
  base (main's own merged contract changes are not this change's edits) and
  the generated TypeScript clients are in sync with the contracts
  (``openapi-typescript`` re-run to a temp file compares byte-identical).

The shapes are driven through the delivered WSGI doubles
(``tests/contract/identity_wsgi.py`` and ``tests/contract/model_registry_wsgi.py``)
so the assertions are the server's actual returned values (VS-5), not frozen
scenario literals. No AWS access: the identity idempotency store is moto-backed.

Run (from the checkout root)::

    uv run pytest tests/contract/test_studio_shell_and_admin.py -q
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))

# The harness import MUST come first: each inserts the service source path and
# sets the env the handlers read at import (their module docstrings). The
# deliberately un-ordered import is required (I001 would sort model_registry
# first; the caller injection is re-applied per call below regardless).
import identity_wsgi as iw
import model_registry_wsgi as mr

ID_BASE = "/tmf-api/identityAccessManagement/v1"
MR_BASE = "/tmf-api/modelRegistryManagement/v1"

IDEMPOTENCY_TABLE = os.environ.get(
    "IDEMPOTENCY_TABLE_NAME", "galaxy-idempotency-contract"
)

#: SHA-256 of the Studio-consumed contracts on the current tree (identity-access
#: 1.4.0 after the merged additive contract changes; model-registry unchanged).
#: This is the current-tree sync guard: the contracts Studio drives match the
#: digests pinned here. The Studio-admin-only no-delta proof below compares the
#: change's own fixed commit range (896ec001..9ee9e47d), so later merged
#: features cannot trip that proof.
CONTRACT_DIGESTS = {
    "openapi/identity-access.yaml": "d3189f034565aedc3e8914a4074f92879a84149ae474ab50afe38eafe0e76322",
    "openapi/model-registry.yaml": "2bde49cd73ca11793cb31c97b72dda326515be3687f90d5513d93e59754b9ccf",
    "asyncapi/model-registry.yaml": "7a0abe10da8ff32707cfe85092a7a88ccd81d1deb5c04261ec8b045c6102076c",
}
#: The Studio change's own fixed commit range: its base on main (the parent of
#: its first implementation commit 807656bb) and its archived head 9ee9e47d.
#: The no-contract-delta proof describes what harden-studio-shell-and-admin
#: itself did, so it compares these fixed commits rather than the current
#: checkout against main; a later merged feature cannot trip it.
STUDIO_CHANGE_BASE = "896ec0017d05ceee7f60ddf1c86564b61a8a8dd5"
STUDIO_CHANGE_HEAD = "9ee9e47d970d2c37acf68de07376f616123b5f04"
#: The contract and AsyncAPI file count (no file added or removed).
CONTRACT_FILE_COUNT = 36

# ---------------------------------------------------------------------------
# Contract loading, schema resolution and a minimal JSON-Schema validator
# ---------------------------------------------------------------------------


def _load_contract(name: str) -> dict[str, Any]:
    return yaml.safe_load((ROOT / "contracts" / "openapi" / name).read_text())


IDENTITY = _load_contract("identity-access.yaml")
REGISTRY = _load_contract("model-registry.yaml")

#: The eight command operations every Studio command goes through.
COMMANDS = [
    (IDENTITY, ID_BASE, "/role", "post"),
    (IDENTITY, ID_BASE, "/role/{id}", "patch"),
    (REGISTRY, MR_BASE, "/modelProfile", "post"),
    (REGISTRY, MR_BASE, "/modelProfile/{id}", "patch"),
    (REGISTRY, MR_BASE, "/modelProfile/{id}/activate", "post"),
    (REGISTRY, MR_BASE, "/modelProfile/{id}/deactivate", "post"),
    (REGISTRY, MR_BASE, "/agentModelBinding", "post"),
    (REGISTRY, MR_BASE, "/agentModelBinding/{id}", "patch"),
]

#: The three PATCH operations (merge-patch content type only).
PATCHES = [
    (IDENTITY, "/role/{id}"),
    (REGISTRY, "/modelProfile/{id}"),
    (REGISTRY, "/agentModelBinding/{id}"),
]


def _resolve(doc: dict[str, Any], node: Any) -> Any:
    """Resolve local ``#/components/...`` references (the only kind used here)."""
    seen: set[str] = set()
    while isinstance(node, dict) and "$ref" in node:
        ref = node["$ref"]
        assert ref.startswith("#/components/"), f"unsupported $ref {ref!r}"
        if ref in seen:
            raise AssertionError(f"reference cycle at {ref}")
        seen.add(ref)
        section, name = ref[len("#/components/") :].split("/", 1)
        node = doc["components"][section][name]
    return node


def _is_type(value: Any, name: str) -> bool:
    if name == "object":
        return isinstance(value, dict)
    if name == "array":
        return isinstance(value, list)
    if name == "string":
        return isinstance(value, str)
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if name == "boolean":
        return isinstance(value, bool)
    if name == "null":
        return value is None
    raise AssertionError(f"unsupported JSON Schema type {name!r}")


def _validate(
    doc: dict[str, Any], schema: Any, value: Any, path: str = "$"
) -> list[str]:
    """Validate ``value`` against a contract schema; return a list of errors.

    Covers the JSON Schema subset the two contracts use: ``$ref``, ``type``
    (single or union), ``enum``/``const``, ``required``, ``properties``,
    ``additionalProperties``, ``items``, ``minLength``/``maxLength``,
    ``minimum``/``maximum``, ``format`` (date-time, uri, uuid) and ``allOf``.
    """
    schema = _resolve(doc, schema)
    errors: list[str] = []
    if not isinstance(schema, dict):
        return errors
    if "allOf" in schema:
        for sub in schema["allOf"]:
            errors.extend(_validate(doc, sub, value, path))
    declared = schema.get("type")
    if declared is not None:
        types = declared if isinstance(declared, list) else [declared]
        if not any(_is_type(value, t) for t in types):
            errors.append(f"{path}: expected {types}, got {type(value).__name__}")
            return errors
    if "const" in schema and value != schema["const"]:
        errors.append(f"{path}: expected const {schema['const']!r}, got {value!r}")
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: {value!r} not in enum {schema['enum']}")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{path}: shorter than minLength {schema['minLength']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(f"{path}: longer than maxLength {schema['maxLength']}")
        fmt = schema.get("format")
        if fmt == "date-time":
            try:
                datetime.fromisoformat(value)
            except ValueError:
                errors.append(f"{path}: not a date-time: {value!r}")
        elif fmt == "uri":
            parsed = urlparse(value)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                errors.append(f"{path}: not a URI: {value!r}")
        elif fmt == "uuid" and not re.fullmatch(
            r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
            r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
            value,
        ):
            errors.append(f"{path}: not a uuid: {value!r}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: below minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: above maximum {schema['maximum']}")
    if isinstance(value, dict):
        for required in schema.get("required", []):
            if required not in value:
                errors.append(f"{path}: missing required {required!r}")
        properties = schema.get("properties", {})
        for key, sub in properties.items():
            if key in value:
                errors.extend(_validate(doc, sub, value[key], f"{path}.{key}"))
        additional = schema.get("additionalProperties", True)
        unknown = set(value) - set(properties)
        if additional is False and unknown:
            errors.append(
                f"{path}: additional properties not allowed: {sorted(unknown)}"
            )
        elif isinstance(additional, dict):
            for key in sorted(unknown):
                errors.extend(_validate(doc, additional, value[key], f"{path}.{key}"))
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(f"{path}: fewer than minItems {schema['minItems']}")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append(f"{path}: more than maxItems {schema['maxItems']}")
        items = schema.get("items")
        if items is not None:
            for index, item in enumerate(value):
                errors.extend(_validate(doc, items, item, f"{path}[{index}]"))
    return errors


def _assert_valid(
    doc: dict[str, Any], schema_name: str, value: Any, label: str
) -> None:
    schema = doc["components"]["schemas"].get(schema_name)
    assert schema is not None, f"schema {schema_name!r} absent from the contract"
    errors = _validate(doc, schema, value, label)
    assert errors == [], f"{label} violates {schema_name}: {errors}"


def _op(doc: dict[str, Any], path: str, method: str) -> dict[str, Any]:
    operation = doc["paths"].get(path, {}).get(method)
    assert operation is not None, f"{method.upper()} {path} missing from contract"
    return operation


def _param(doc: dict[str, Any], path: str, method: str, name: str) -> dict[str, Any]:
    for parameter in _op(doc, path, method).get("parameters", []):
        resolved = _resolve(doc, parameter)
        if resolved.get("name") == name:
            return resolved
    raise AssertionError(f"{method.upper()} {path} declares no {name!r} parameter")


def _param_names(doc: dict[str, Any], path: str, method: str) -> list[str]:
    return [
        _resolve(doc, p).get("name")
        for p in _op(doc, path, method).get("parameters", [])
    ]


# ---------------------------------------------------------------------------
# Harness fixtures and call helpers (per-call caller injection)
# ---------------------------------------------------------------------------


def _clear_idempotency_table() -> None:
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    desc = client.describe_table(TableName=IDEMPOTENCY_TABLE)["Table"]
    key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
    start_key: dict | None = None
    while True:
        resp = client.scan(
            TableName=IDEMPOTENCY_TABLE,
            **({"ExclusiveStartKey": start_key} if start_key else {}),
        )
        for item in resp.get("Items", []):
            client.delete_item(
                TableName=IDEMPOTENCY_TABLE, Key={a: item[a] for a in key_attrs}
            )
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            break


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_table() -> object:
    """A moto-backed DynamoDB idempotency table for the identity commands."""
    import boto3
    from moto import mock_aws

    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=IDEMPOTENCY_TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield


@pytest.fixture(autouse=True)
def _fresh_state() -> object:
    iw.reset_harness()
    mr.reset_harness()
    iw.set_caller(iw.ADMIN_CALLER)
    mr.set_caller(mr.ADMIN_CALLER)
    _clear_idempotency_table()
    yield


def _id_call(
    method: str,
    path: str,
    *,
    headers: dict[str, str | None] | None = None,
    json_body: Any = None,
    content_type: str = "application/json",
) -> Any:
    with iw.caller_injection():
        return iw.call(
            method,
            ID_BASE + path,
            headers=headers,
            json_body=json_body,
            content_type=content_type,
        )


def _mr_call(
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: Any = None,
    raw_body: str | None = None,
    content_type: str = "application/json",
) -> Any:
    with mr.caller_injection():
        return mr.call(
            method,
            MR_BASE + path,
            headers=headers,
            json_body=json_body,
            raw_body=raw_body,
            content_type=content_type,
        )


# ---------------------------------------------------------------------------
# Contract declarations: idempotency key, merge-patch, the no-key test, query
# ---------------------------------------------------------------------------


def test_studio_contract__declarations__idempotency_key_required_on_commands_and_absent_on_test() -> (
    None
):
    """The contract requires the key on the eight Studio commands and declares
    none on the side-effect-free connectivity test (design › D4, T6, V-5)."""
    for doc, _base, path, method in COMMANDS:
        param = _param(doc, path, method, "Idempotency-Key")
        assert param["in"] == "header", f"{method.upper()} {path}: key is not a header"
        assert param["required"] is True, f"{method.upper()} {path}: key not required"

    # POST /modelProfile/{id}/test: no Idempotency-Key parameter and no body.
    test_op = _op(REGISTRY, "/modelProfile/{id}/test", "post")
    assert "Idempotency-Key" not in _param_names(
        REGISTRY, "/modelProfile/{id}/test", "post"
    )
    assert "requestBody" not in test_op, "the connectivity test must declare no body"
    assert test_op["operationId"] == "testModelProfile"


def test_studio_contract__declarations__merge_patch_content_type_on_the_three_patches() -> (
    None
):
    """Role, model profile and agent binding PATCHes accept merge-patch only."""
    for doc, path in PATCHES:
        request_body = _op(doc, path, "patch").get("requestBody")
        assert request_body is not None, f"PATCH {path} declares no requestBody"
        content_types = list(request_body["content"].keys())
        assert content_types == ["application/merge-patch+json"], (
            f"PATCH {path} content types: {content_types}"
        )


def test_studio_contract__declarations__audit_and_list_query_parameters() -> None:
    """The audit and list query parameters Studio sends are the contract's."""
    audit = IDENTITY["paths"]["/auditEntry"]["get"]
    assert audit["operationId"] == "listAuditEntry"
    names = _param_names(IDENTITY, "/auditEntry", "get")
    for expected in (
        "limit",
        "offset",
        "fields",
        "actor",
        "action",
        "outcome",
        "createdFrom",
        "createdTo",
    ):
        assert expected in names, f"GET /auditEntry lacks {expected!r}"
    assert _param(IDENTITY, "/auditEntry", "get", "outcome")["schema"]["enum"] == [
        "success",
        "denied",
        "failed",
    ]
    for field in ("createdFrom", "createdTo"):
        schema = _param(IDENTITY, "/auditEntry", "get", field)["schema"]
        assert schema["type"] == "string" and schema["format"] == "date-time"
    for name in ("actor", "action"):
        assert (
            _param(IDENTITY, "/auditEntry", "get", name)["schema"]["type"] == "string"
        )
    limit_schema = _param(IDENTITY, "/auditEntry", "get", "limit")["schema"]
    assert limit_schema["type"] == "integer"
    assert limit_schema["minimum"] <= 200 <= limit_schema["maximum"]

    # The lists Studio reads with limit=200 (role, modelProfile, agentModelBinding,
    # registryAuditEntry) all declare the TMF630 limit parameter.
    for doc, path in (
        (IDENTITY, "/role"),
        (REGISTRY, "/modelProfile"),
        (REGISTRY, "/agentModelBinding"),
        (REGISTRY, "/registryAuditEntry"),
    ):
        limit = _param(doc, path, "get", "limit")
        assert limit["schema"]["type"] == "integer"
        assert limit["schema"]["minimum"] <= 200 <= limit["schema"]["maximum"]

    registry_audit = REGISTRY["paths"]["/registryAuditEntry"]["get"]
    assert registry_audit["operationId"] == "listRegistryAuditEntry"
    assert _param(REGISTRY, "/registryAuditEntry", "get", "targetType")["schema"][
        "enum"
    ] == ["modelProfile", "agentModelBinding"]
    assert "action" in _param_names(REGISTRY, "/registryAuditEntry", "get")


# ---------------------------------------------------------------------------
# Studio-built request bodies
# ---------------------------------------------------------------------------


#: The exact bodies the Studio dialogs build (design › UI › Role definitions
#: screen, › Model registry screen, › Forms and validation; tasks 2.1, 2.2).
STUDIO_ROLE_CREATES = [
    {"name": "billingClerk", "description": "Can read billing-bridge records."},
    {"name": "billingClerk"},  # description omitted when blank
]
STUDIO_ROLE_UPDATES = [
    {
        "name": "billingOfficer",
        "description": "Can read billing-bridge and inventory records.",
    },
    {"description": "Platform administrator."},  # system-role edit: description only
    {"name": "billingOfficer"},  # description unchanged
]
STUDIO_PROFILE_CREATES = [
    {
        "name": "slowpoke",
        "provider": "vllm",
        "baseUrl": "https://vllm.example.test/v1",
        "modelId": "llama-3",
        "authType": "apiKey",
        "secretReference": "galaxy-model-slowpoke",
        "timeoutSeconds": 90,
        "maxTokens": 2048,
    },  # no fallback: the key is omitted, never null
    {
        "name": "reasoning",
        "provider": "openai",
        "baseUrl": "https://api.openai.com/v1",
        "modelId": "gpt-4o",
        "authType": "apiKey",
        "secretReference": "arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-new-a1b2c3",
        "timeoutSeconds": 60,
        "maxTokens": 4096,
        "fallbackProfileName": "fast",
    },
]
STUDIO_PROFILE_UPDATES = [
    {"modelId": "claude-3-5-sonnet-20241022"},
    {"secretReference": "galaxy-model-sec-new"},
    {"fallbackProfileName": None},  # cleared fallback on update
    {
        "provider": "openai",
        "baseUrl": "https://api.openai.com/v1",
        "modelId": "gpt-4o",
        "authType": "apiKey",
        "secretReference": "galaxy-model-openai-primary",
        "timeoutSeconds": 60,
        "maxTokens": 4096,
    },
]
STUDIO_BINDING_CREATE = {"agent": "catalog-design", "profileName": "reasoning"}
STUDIO_BINDING_UPDATE = {"profileName": "fast"}


def test_studio_contract__request_bodies__validate_against_contract_schemas() -> None:
    """Every Studio-built body validates against the contract schema, and the
    forbidden keys never appear."""
    for body in STUDIO_ROLE_CREATES:
        _assert_valid(IDENTITY, "RoleCreate", body, "RoleCreate")
        assert set(body) <= {"name", "description"}
        assert body["name"]
    for body in STUDIO_ROLE_UPDATES:
        assert body, "an empty-diff role body is never sent"
        _assert_valid(IDENTITY, "RoleUpdate", body, "RoleUpdate")
        assert set(body) <= {"name", "description"}
        for forbidden in ("isSystem", "id", "href", "@type", "createdAt", "updatedAt"):
            assert forbidden not in body
    for body in STUDIO_PROFILE_CREATES:
        _assert_valid(REGISTRY, "ModelProfileCreate", body, "ModelProfileCreate")
        assert "state" not in body and body["name"]
        # An absent fallback is omitted (never null on create); a chosen one is a string.
        if "fallbackProfileName" in body:
            assert (
                isinstance(body["fallbackProfileName"], str)
                and body["fallbackProfileName"]
            )
    for body in STUDIO_PROFILE_UPDATES:
        assert body, "an empty-diff profile body is never sent"
        _assert_valid(REGISTRY, "ModelProfileUpdate", body, "ModelProfileUpdate")
        for forbidden in ("name", "state", "id", "href", "@type"):
            assert forbidden not in body
        if "fallbackProfileName" in body:
            assert body["fallbackProfileName"] is None or isinstance(
                body["fallbackProfileName"], str
            )
    _assert_valid(
        REGISTRY,
        "AgentModelBindingCreate",
        STUDIO_BINDING_CREATE,
        "AgentModelBindingCreate",
    )
    _assert_valid(
        REGISTRY,
        "AgentModelBindingUpdate",
        STUDIO_BINDING_UPDATE,
        "AgentModelBindingUpdate",
    )
    assert set(STUDIO_BINDING_CREATE) == {"agent", "profileName"}
    assert set(STUDIO_BINDING_UPDATE) == {"profileName"}

    # The closed schemas reject the forbidden keys (non-vacuous guard): an
    # update that tried to change name/state/agent is refused by the schema.
    assert _validate(
        REGISTRY,
        REGISTRY["components"]["schemas"]["ModelProfileUpdate"],
        {"name": "renamed"},
        "x",
    )
    assert _validate(
        REGISTRY,
        REGISTRY["components"]["schemas"]["ModelProfileUpdate"],
        {"state": "inactive"},
        "x",
    )
    assert _validate(
        REGISTRY,
        REGISTRY["components"]["schemas"]["ModelProfileCreate"],
        {"name": "x"},
        "x",
    )
    assert _validate(
        REGISTRY,
        REGISTRY["components"]["schemas"]["AgentModelBindingUpdate"],
        {"profileName": "fast", "agent": "other"},
        "x",
    )


# ---------------------------------------------------------------------------
# Header, content-type, query and error behaviour through the doubles
# ---------------------------------------------------------------------------


def test_studio_contract__headers__commands_require_key_and_test_accepts_none() -> None:
    """The doubles enforce the declared key rules: 400 MissingIdempotencyKey
    without the key on every command; 200 with and without a key on the test."""
    # Identity: POST /role without a key -> TMF 400; with a key -> 201.
    no_key_role = _id_call("POST", "/role", json_body={"name": "billingClerk"})
    assert no_key_role.status == 400, no_key_role.body
    assert no_key_role.body["reason"] == "MissingIdempotencyKey"
    _assert_valid(IDENTITY, "Error", no_key_role.body, "Error")
    assert no_key_role.headers.get("x-correlation-id")

    created_role = _id_call(
        "POST",
        "/role",
        headers={
            "Idempotency-Key": "key-contract-role-create",
            "X-Correlation-Id": "corr-contract-role-create",
        },
        json_body=STUDIO_ROLE_CREATES[0],
    )
    assert created_role.status == 201, created_role.body
    assert created_role.headers["x-correlation-id"] == "corr-contract-role-create"
    _assert_valid(IDENTITY, "Role", created_role.body, "Role")

    # PATCH /role/{id} without a key -> 400; with merge-patch + key -> 200.
    no_key_patch = _id_call(
        "PATCH",
        f"/role/{created_role.body['id']}",
        headers={"Content-Type": "application/merge-patch+json"},
        json_body={"description": "Updated description."},
        content_type="application/merge-patch+json",
    )
    assert no_key_patch.status == 400, no_key_patch.body
    assert no_key_patch.body["reason"] == "MissingIdempotencyKey"
    patched_role = _id_call(
        "PATCH",
        f"/role/{created_role.body['id']}",
        headers={
            "Idempotency-Key": "key-contract-role-patch",
            "X-Correlation-Id": "corr-contract-role-patch",
        },
        json_body={"description": "Updated description."},
        content_type="application/merge-patch+json",
    )
    assert patched_role.status == 200, patched_role.body
    assert patched_role.headers["x-correlation-id"] == "corr-contract-role-patch"
    _assert_valid(IDENTITY, "Role", patched_role.body, "Role")

    # Model registry: every command answers 400 without the key and 2xx with it.
    mr_no_key_create = _mr_call(
        "POST", "/modelProfile", json_body=STUDIO_PROFILE_CREATES[0]
    )
    assert mr_no_key_create.status == 400, mr_no_key_create.body
    assert mr_no_key_create.body["reason"] == "MissingIdempotencyKey"
    _assert_valid(REGISTRY, "Error", mr_no_key_create.body, "Error")

    created_profile = _mr_call(
        "POST",
        "/modelProfile",
        headers={
            "Idempotency-Key": "key-contract-profile-create",
            "X-Correlation-Id": "corr-contract-profile-create",
        },
        json_body=STUDIO_PROFILE_CREATES[0],
    )
    assert created_profile.status == 201, created_profile.body
    assert created_profile.headers["x-correlation-id"] == "corr-contract-profile-create"
    _assert_valid(REGISTRY, "ModelProfile", created_profile.body, "ModelProfile")

    fast_id = str(mr.FAST_ID)
    for path, body, content_type in (
        (
            f"/modelProfile/{mr.FAST_ID}",
            STUDIO_PROFILE_UPDATES[0],
            "application/merge-patch+json",
        ),
        (
            f"/agentModelBinding/{mr.BINDING_ID}",
            STUDIO_BINDING_UPDATE,
            "application/merge-patch+json",
        ),
    ):
        no_key = _mr_call("PATCH", path, json_body=body, content_type=content_type)
        assert no_key.status == 400, (path, no_key.body)
        assert no_key.body["reason"] == "MissingIdempotencyKey"
    # Each command body is valid and unique for the clean harness inventory.
    command_create = {
        "name": "contract-command-profile",
        "provider": "openai",
        "baseUrl": "https://api.openai.com/v1",
        "modelId": "gpt-4o",
        "authType": "apiKey",
        "secretReference": "galaxy-model-contract-command",
        "timeoutSeconds": 60,
        "maxTokens": 4096,
    }
    post_commands = [
        ("/modelProfile", command_create),
        (f"/modelProfile/{mr.OFF_ID}/activate", None),
        (f"/modelProfile/{mr.FAST_ID}/deactivate", None),
        ("/agentModelBinding", STUDIO_BINDING_CREATE),
    ]
    for index, (path, body) in enumerate(post_commands):
        no_key = _mr_call("POST", path, json_body=body)
        assert no_key.status == 400, (path, no_key.body)
        assert no_key.body["reason"] == "MissingIdempotencyKey"
        with_key = _mr_call(
            "POST",
            path,
            headers={
                "Idempotency-Key": f"key-contract-command-{index}",
                "X-Correlation-Id": f"corr-contract-command-{index}",
            },
            json_body=body,
        )
        assert with_key.status in (200, 201), (path, with_key.body)
        assert with_key.headers["x-correlation-id"] == f"corr-contract-command-{index}"

    # The connectivity test declares no key and no body: 200 both with and
    # without an Idempotency-Key (the read-only probe).
    test_without = _mr_call("POST", f"/modelProfile/{fast_id}/test")
    assert test_without.status == 200, test_without.body
    assert test_without.body["status"] in ("healthy", "unhealthy")
    test_with = _mr_call(
        "POST",
        f"/modelProfile/{mr.FAST_ID}/test",
        headers={"Idempotency-Key": "key-should-be-ignored"},
    )
    assert test_with.status == 200, test_with.body
    assert "Idempotency-Key" not in _param_names(
        REGISTRY, "/modelProfile/{id}/test", "post"
    )


def test_studio_contract__queries__studio_query_mapping_validates_and_narrows() -> None:
    """The Studio query mapping validates against contract parameters, is
    accepted by the handler, and an invalid enum/date is the server's 400."""
    # Studio's list query is always {"limit": 200} (ADMIN_LIST_LIMIT).
    list_query = {"limit": 200}
    for doc, path in (
        (IDENTITY, "/role"),
        (REGISTRY, "/modelProfile"),
        (REGISTRY, "/agentModelBinding"),
        (REGISTRY, "/registryAuditEntry"),
    ):
        limit_schema = _param(doc, path, "get", "limit")["schema"]
        assert _validate(doc, limit_schema, list_query["limit"], "limit") == []

    roles = _id_call("GET", "/role?" + urlencode(list_query))
    assert roles.status == 200, roles.body
    assert int(roles.headers["x-total-count"]) == len(roles.body)
    assert int(roles.headers["x-result-count"]) == len(roles.body)
    _assert_valid(IDENTITY, "RoleCollection", roles.body, "RoleCollection")

    profiles = _mr_call("GET", "/modelProfile?" + urlencode(list_query))
    assert profiles.status == 200, profiles.body
    assert int(profiles.headers["x-total-count"]) == len(profiles.body)
    assert int(profiles.headers["x-result-count"]) == len(profiles.body)
    _assert_valid(
        REGISTRY, "ModelProfileCollection", profiles.body, "ModelProfileCollection"
    )

    bindings = _mr_call("GET", "/agentModelBinding?" + urlencode(list_query))
    assert bindings.status == 200, bindings.body
    assert int(bindings.headers["x-total-count"]) == len(bindings.body)

    registry_audit = _mr_call("GET", "/registryAuditEntry?" + urlencode(list_query))
    assert registry_audit.status == 200, registry_audit.body
    _assert_valid(
        REGISTRY,
        "RegistryAuditEntryCollection",
        registry_audit.body,
        "RegistryAuditEntryCollection",
    )

    # Studio's audit query mapping: trimmed actor/action, chosen outcome as the
    # contract enum, the datetime-local window converted to UTC ISO 8601, and
    # empty fields omitted (no key present at all).
    studio_audit_query: dict[str, Any] = {
        "limit": 200,
        "actor": "admin-contract-sub",
        "action": "assignment.create",
        "outcome": "success",
        "createdFrom": "2026-12-04T10:05:00Z",
        "createdTo": "2026-12-04T10:15:00Z",
    }
    for name, value in studio_audit_query.items():
        schema = _param(IDENTITY, "/auditEntry", "get", name)["schema"]
        assert _validate(IDENTITY, schema, value, name) == [], name
    filtered = _id_call("GET", "/auditEntry?" + urlencode(studio_audit_query))
    assert filtered.status == 200, filtered.body
    _assert_valid(
        IDENTITY, "AuditEntryCollection", filtered.body, "AuditEntryCollection"
    )
    assert int(filtered.headers["x-total-count"]) == len(filtered.body)

    # Empty filters are omitted: with no filter applied the Studio mapping
    # sends only {"limit": 200} and the read returns the unfiltered list.
    empty_filters_query = {"limit": 200}
    for omitted in ("actor", "action", "outcome", "createdFrom", "createdTo"):
        assert omitted not in empty_filters_query
    minimal = _id_call("GET", "/auditEntry?" + urlencode(empty_filters_query))
    assert minimal.status == 200, minimal.body
    assert int(minimal.headers["x-total-count"]) >= 1

    # Invalid enum / date-time values are the server's TMF 400 (contract
    # validation), not a silent pass-through.
    for bad_query in (
        {"limit": 200, "outcome": "pending"},
        {"limit": 200, "createdFrom": "not-a-date"},
        {"limit": 200, "createdTo": "2026-13-40"},
    ):
        bad = _id_call("GET", "/auditEntry?" + urlencode(bad_query))
        assert bad.status == 400, (bad_query, bad.status, bad.body)
        _assert_valid(IDENTITY, "Error", bad.body, "Error")
        assert bad.body["reason"] == "InvalidInput"
        assert bad.headers.get("x-correlation-id")


def test_studio_contract__errors__tmf_error_shape_and_correlation_id_header() -> None:
    """Every refusal is the TMF Error shape (code, reason, message, status) and
    the correlation id comes from the X-Correlation-Id header, echoed."""
    # 400 identity (missing key) echoes the request correlation id.
    bad_role = _id_call(
        "POST",
        "/role",
        headers={"X-Correlation-Id": "corr-contract-400"},
        json_body={"name": "billingClerk"},
    )
    assert bad_role.status == 400 and bad_role.body["reason"] == "MissingIdempotencyKey"
    assert set(bad_role.body) <= {"code", "reason", "message", "status"}
    assert bad_role.body["code"] == "400" and bad_role.body["status"] == "400"
    assert "correlationId" not in bad_role.body
    assert bad_role.headers["x-correlation-id"] == "corr-contract-400"
    _assert_valid(IDENTITY, "Error", bad_role.body, "Error")

    # 400 model registry (missing key) echoes the request correlation id.
    bad_profile = _mr_call(
        "POST",
        "/modelProfile",
        headers={"X-Correlation-Id": "corr-contract-400-mr"},
        json_body=STUDIO_PROFILE_CREATES[0],
    )
    assert (
        bad_profile.status == 400
        and bad_profile.body["reason"] == "MissingIdempotencyKey"
    )
    assert bad_profile.headers["x-correlation-id"] == "corr-contract-400-mr"
    _assert_valid(REGISTRY, "Error", bad_profile.body, "Error")

    # 403 identity (non-admin) - TMF Error shape + header, no data.
    iw.set_caller(iw.PLAIN_USER_CALLER)
    denied = _id_call(
        "GET", "/role?limit=200", headers={"X-Correlation-Id": "corr-contract-403"}
    )
    assert denied.status == 403, denied.body
    assert denied.body["reason"] == "Forbidden"
    assert set(denied.body) <= {"code", "reason", "message", "status"}
    assert denied.headers["x-correlation-id"] == "corr-contract-403"
    assert "x-total-count" not in denied.headers
    _assert_valid(IDENTITY, "Error", denied.body, "Error")
    iw.set_caller(iw.ADMIN_CALLER)

    # 404 model registry (unknown profile id).
    missing = _mr_call(
        "GET",
        "/modelProfile/00000000-0000-4000-8000-000000000099",
        headers={"X-Correlation-Id": "corr-contract-404"},
    )
    assert missing.status == 404, missing.body
    assert missing.headers["x-correlation-id"] == "corr-contract-404"
    _assert_valid(REGISTRY, "Error", missing.body, "Error")

    # 409 model registry (duplicate profile name) - server message naming it.
    _mr_call(
        "POST",
        "/modelProfile",
        headers={"Idempotency-Key": "key-contract-409-first"},
        json_body=STUDIO_PROFILE_CREATES[0],
    )
    duplicate = _mr_call(
        "POST",
        "/modelProfile",
        headers={
            "Idempotency-Key": "key-contract-409-second",
            "X-Correlation-Id": "corr-contract-409",
        },
        json_body=STUDIO_PROFILE_CREATES[0],
    )
    assert duplicate.status == 409, duplicate.body
    assert duplicate.body["reason"] == "Conflict"
    assert duplicate.body.get("message"), "the conflict must carry the server message"
    assert duplicate.headers["x-correlation-id"] == "corr-contract-409"
    _assert_valid(REGISTRY, "Error", duplicate.body, "Error")

    # Identity system-role name is immutable at the server (unchanged 200): the
    # patch of a system role's name leaves the name as the server returned it.
    unchanged = _id_call(
        "PATCH",
        f"/role/{iw.ROLE_ADMIN_ID}",
        headers={
            "Idempotency-Key": "key-contract-sysrole",
            "X-Correlation-Id": "corr-contract-sysrole",
        },
        json_body={"name": "renamed"},
        content_type="application/merge-patch+json",
    )
    assert unchanged.status == 200, unchanged.body
    assert unchanged.body["name"] == "admin"
    assert unchanged.headers["x-correlation-id"] == "corr-contract-sysrole"
    _assert_valid(IDENTITY, "Role", unchanged.body, "Role")


def test_studio_contract__responses__shapes_match_contract_schemas() -> None:
    """Every response body Studio parses validates against its contract schema
    (the collections, resources and the resolution/result shapes)."""
    # Identity: roles and audit entries (use the seeded audit row for a valid
    # uuid id; the harness's runtime-created row ids are the fake's 'None').
    roles = _id_call("GET", "/role?limit=200")
    for role in roles.body:
        _assert_valid(IDENTITY, "Role", role, "Role")
    audit_page = _id_call("GET", "/auditEntry?limit=200")
    assert isinstance(audit_page.body, list) and audit_page.body
    for entry in audit_page.body:
        _assert_valid(IDENTITY, "AuditEntry", entry, "AuditEntry")
    seeded_entry = _id_call("GET", f"/auditEntry/{iw.AUDIT_ID}")
    assert seeded_entry.status == 200
    _assert_valid(IDENTITY, "AuditEntry", seeded_entry.body, "AuditEntry")

    # Model registry: profiles, bindings, test result, resolution, registry
    # audit entries.
    profiles = _mr_call("GET", "/modelProfile?limit=200")
    for profile in profiles.body:
        _assert_valid(REGISTRY, "ModelProfile", profile, "ModelProfile")
    bindings = _mr_call("GET", "/agentModelBinding?limit=200")
    for binding in bindings.body:
        _assert_valid(REGISTRY, "AgentModelBinding", binding, "AgentModelBinding")
    test_result = _mr_call("POST", f"/modelProfile/{mr.FAST_ID}/test")
    assert test_result.status == 200
    _assert_valid(
        REGISTRY, "ModelProfileTestResult", test_result.body, "ModelProfileTestResult"
    )
    resolved = _mr_call("GET", "/modelProfileResolution/fast")
    assert resolved.status == 200, resolved.body
    _assert_valid(
        REGISTRY, "ModelProfileResolution", resolved.body, "ModelProfileResolution"
    )
    registry_audit = _mr_call("GET", "/registryAuditEntry?limit=200")
    for entry in registry_audit.body:
        _assert_valid(REGISTRY, "RegistryAuditEntry", entry, "RegistryAuditEntry")

    # The connectivity test result carries no credential value (sentinel set
    # is empty in the harness; the result shape has no credential field).
    assert "secretReference" not in test_result.body
    assert "secretValue" not in test_result.body


# ---------------------------------------------------------------------------
# Digest guard and generated-client sync
# ---------------------------------------------------------------------------


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(ROOT), *args], check=False, capture_output=True, text=True
    )


def _studio_change_range() -> tuple[str, str]:
    """The Studio change's own fixed commit range: base on main -> archived head.

    The no-contract-delta proof describes what ``harden-studio-shell-and-admin``
    itself altered, so it compares its base on main (``896ec001``, the parent of
    its first implementation commit ``807656bb``) with its archived head
    ``9ee9e47d``. A later feature merged into main therefore cannot trip it.
    """
    resolved: list[str] = []
    for ref in (STUDIO_CHANGE_BASE, STUDIO_CHANGE_HEAD):
        result = _git("rev-parse", "--verify", f"{ref}^{{commit}}")
        assert result.returncode == 0, (
            f"unknown Studio change commit {ref}: {result.stderr}"
        )
        resolved.append(result.stdout.strip())
    return resolved[0], resolved[1]


def test_studio_contract__contracts__digest_guard_unchanged() -> None:
    """The Studio-consumed contracts match the current tree's digests
    (identity-access 1.4.0 after the merged additive changes; model-registry
    unchanged), and the Studio shell/admin change itself added no contract or
    AsyncAPI delta: its own fixed commit range 896ec001..9ee9e47d is unchanged
    for contracts/** (so a later merged feature cannot trip the proof)."""
    contract_root = ROOT / "contracts"
    files = sorted(
        [p for p in (contract_root / "openapi").rglob("*.yaml")]
        + [p for p in (contract_root / "asyncapi").rglob("*.yaml")]
    )
    assert len(files) == CONTRACT_FILE_COUNT, (
        f"expected {CONTRACT_FILE_COUNT} contract files, found {len(files)}"
    )
    digests = {
        str(p.relative_to(contract_root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in files
    }
    for rel, expected in CONTRACT_DIGESTS.items():
        assert rel in digests, f"contract missing: {rel}"
        assert digests[rel] == expected, f"contract changed: {rel}"
    # Studio-admin-only proof: its own fixed commit range changed no contract or
    # AsyncAPI file (later merged features cannot trip this).
    base, head = _studio_change_range()
    changed = [
        line.strip()
        for line in _git(
            "diff", "--name-only", base, head, "--", "contracts"
        ).stdout.splitlines()
        if line.strip()
    ]
    assert changed == [], f"contracts changed by the Studio admin change: {changed}"
    untracked = [
        line.strip()
        for line in _git(
            "ls-files", "--others", "--exclude-standard", "contracts"
        ).stdout.splitlines()
        if line.strip()
    ]
    assert untracked == [], f"untracked contracts in the working tree: {untracked}"


def _openapi_typescript_bin() -> Path:
    candidates = [
        ROOT
        / "packages"
        / "api-clients"
        / "node_modules"
        / ".bin"
        / "openapi-typescript",
        ROOT / "node_modules" / ".bin" / "openapi-typescript",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    found = shutil.which("openapi-typescript")
    if found:
        return Path(found)
    if shutil.which("npx"):
        # Resolve through npx without executing an arbitrary command: the
        # package is a committed devDependency of @galaxy/api-clients.
        return Path("npx")
    raise AssertionError(
        "openapi-typescript is not installed — run `npm ci --ignore-scripts` at the repo root"
    )


def test_studio_contract__generated_clients__in_sync_with_contracts() -> None:
    """The generated TypeScript clients match the contracts byte-for-byte (the
    codegen re-run in a temp file equals the committed output), and every
    operation Studio calls is present in them."""
    bin_path = _openapi_typescript_bin()
    generated_dir = ROOT / "packages" / "api-clients" / "src" / "generated"
    pkg_root = ROOT / "packages" / "api-clients"
    for contract_name, generated_name in (
        ("identity-access.yaml", "identity-access.ts"),
        ("model-registry.yaml", "model-registry.ts"),
    ):
        with tempfile.TemporaryDirectory(prefix="studio-codegen-") as tmp:
            out = Path(tmp) / generated_name
            argv = (
                [
                    "npx",
                    "openapi-typescript",
                    str(ROOT / "contracts" / "openapi" / contract_name),
                    "--output",
                    str(out),
                ]
                if bin_path.name == "npx"
                else [
                    str(bin_path),
                    str(ROOT / "contracts" / "openapi" / contract_name),
                    "--output",
                    str(out),
                ]
            )
            completed = subprocess.run(
                argv,
                cwd=pkg_root,
                check=False,
                capture_output=True,
                text=True,
                timeout=120,
            )
            assert completed.returncode == 0, (
                f"openapi-typescript failed for {contract_name}: {completed.stderr}"
            )
            expected = (generated_dir / generated_name).read_bytes()
            actual = out.read_bytes()
            assert actual == expected, (
                f"{generated_name} is out of sync with {contract_name} — "
                "run `npm run codegen --workspace @galaxy/api-clients`"
            )

    identity_ts = (generated_dir / "identity-access.ts").read_text()
    registry_ts = (generated_dir / "model-registry.ts").read_text()
    for op, source in (
        ("listRole", identity_ts),
        ("createRole", identity_ts),
        ("patchRole", identity_ts),
        ("listAuditEntry", identity_ts),
        ("getAuditEntry", identity_ts),
        ("listModelProfile", registry_ts),
        ("createModelProfile", registry_ts),
        ("patchModelProfile", registry_ts),
        ("activateModelProfile", registry_ts),
        ("deactivateModelProfile", registry_ts),
        ("testModelProfile", registry_ts),
        ("listAgentModelBinding", registry_ts),
        ("createAgentModelBinding", registry_ts),
        ("patchAgentModelBinding", registry_ts),
        ("listRegistryAuditEntry", registry_ts),
    ):
        assert f'operations["{op}"]' in source, f"generated client lacks operation {op}"

    for schema_name, source in (
        ("RoleCreate", identity_ts),
        ("RoleUpdate", identity_ts),
        ("ModelProfileCreate", registry_ts),
        ("ModelProfileUpdate", registry_ts),
        ("AgentModelBindingCreate", registry_ts),
        ("AgentModelBindingUpdate", registry_ts),
    ):
        assert re.search(rf"\b{schema_name}\b", source), (
            f"generated client lacks schema {schema_name}"
        )

    clients_ts = (pkg_root / "src" / "clients.ts").read_text()
    assert "createIdentityAccessClient" in clients_ts
    assert "createModelRegistryClient" in clients_ts
