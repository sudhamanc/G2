"""Integration suite: the hardened Studio admin flows against the delivered
contract WSGI doubles (task 5.2 of harden-studio-shell-and-admin).

The real ``identity_access.router.handler`` and ``model_registry.router.handler``
run in-process behind ``tests/contract/identity_wsgi.py`` and
``tests/contract/model_registry_wsgi.py`` (no AWS, no network; the identity
idempotency store is moto-backed, the DSQL/Secrets/publisher/probe seams are the
services' in-memory fakes). For the model-registry admin gate the suite installs
a faithful stand-in for the **deployed** Cedar policy set (``adminFullAccess``
for an admin User; ``readModelRegistry`` for any authenticated User or Client;
every other action implicitly denied — fail closed), mirroring
``tests/security/test_model_registry_security.py``.

Covered legs (design › Test criteria › Integration tests):

* a created role and an updated role's name/description persist and reappear
  on re-read, and write their ``identity_audit_entry`` rows;
* a system role's name change is refused by the delivered server (the name is
  never applied), and a rename conflict 409 leaves exactly one role of each
  name;
* a profile create/edit, activate/deactivate, connectivity test result and
  bind/rebind persist and reappear on re-read;
* the rebind of ``order-intake`` from ``reasoning`` to ``fast`` is visible to
  the next profile resolution (returns ``fast``'s configuration) with no deploy;
* a duplicate submission with the same ``Idempotency-Key`` returns the original
  result and applies the change once (identity role replay; model-registry
  natural-key duplicate 409 / rebind state);
* a non-admin caller is refused 403 with no data and no change (server
  decision), and an access change with a new token flips the server decision;
* role/profile/binding commands write their audit entries (registry audit with
  the changed field's old and new values) and announce
  ``ModelProfileStateChangeEvent`` / ``AgentModelBindingChangeEvent`` with the
  unchanged CloudEvents shape from ``contracts/asyncapi/model-registry.yaml``;
* the audit filters narrow the read (platform audit and registry audit);
* the seeded ``admin`` role is a system role precondition (task 4.1's seed
  test, failing loudly if the seed task has not landed).

All assertions read the server's returned values (VS-5) — never frozen scenario
literals. Deterministic, sequential, no cloud calls.

Run (from the checkout root)::

    uv run pytest tests/integration/test_studio_shell_and_admin.py -q
"""

from __future__ import annotations

import importlib.util
import os
import re
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))

# The harness imports MUST come first (each inserts the service source path and
# sets the env the handlers read at import; the block is deliberately not
# isort-ordered — I001 suppressed).
import identity_wsgi as iw  # noqa: I001
import model_registry_wsgi as mr

from galaxy_common.policy import IsAuthorizedResult
from model_registry import deps as model_registry_deps

ID_BASE = "/tmf-api/identityAccessManagement/v1"
MR_BASE = "/tmf-api/modelRegistryManagement/v1"
IDEMPOTENCY_TABLE = os.environ.get(
    "IDEMPOTENCY_TABLE_NAME", "galaxy-idempotency-contract"
)

ADMIN_ROLE_TEXT = "Platform administrator — sees all customers and all admin APIs."
UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
TMF_ERROR_KEYS = {
    "code",
    "reason",
    "message",
    "status",
    "@type",
    "@baseType",
    "@schemaLocation",
}

#: A realistic Studio profile create body (the design's slowpoke fixture).
SLOWPOKE_CREATE = {
    "name": "slowpoke",
    "provider": "vllm",
    "baseUrl": "https://vllm.example.test/v1",
    "modelId": "llama-3",
    "authType": "apiKey",
    "secretReference": "galaxy-model-slowpoke",
    "timeoutSeconds": 90,
    "maxTokens": 2048,
}


# ---------------------------------------------------------------------------
# The deployed Cedar semantics stand-in (model-registry admin gate)
# ---------------------------------------------------------------------------


class DeployedCedarSemantics:
    """Evaluates the two deployed model-registry policy statements.

    ``adminFullAccess``: an admin ``User`` permits everything.
    ``name/modelRegistryRead``: any authenticated ``User`` or ``Client`` may
    read. Every admin action (``manageModelProfile``,
    ``manageAgentModelBinding``, ``testModelProfile``,
    ``readModelRegistryAudit``) has no dedicated permit and rides the admin
    blanket — a non-admin and every Client deny (fail closed).
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.raises: Exception | None = None

    def is_authorized(
        self,
        *,
        policy_store_id: str,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> IsAuthorizedResult:
        self.calls.append(
            {
                "principal": principal,
                "action": action,
                "resource": resource,
                "context": context,
                "entities": entities,
            }
        )
        if self.raises is not None:
            raise self.raises
        kind = str(principal.get("entityType"))
        action_id = str(action.get("actionId"))
        roles: set[str] = set()
        if kind == "User":
            principal_id = str(principal.get("entityId"))
            for entity in entities or []:
                identifier = entity.get("identifier") or {}
                if (
                    identifier.get("entityType") == "User"
                    and identifier.get("entityId") == principal_id
                ):
                    attributes = entity.get("attributes") or {}
                    roles = {
                        str(item.get("string"))
                        for item in (attributes.get("roles") or {}).get("set", [])
                        if isinstance(item, dict)
                    }
                    break
        if kind == "User" and "admin" in roles:
            return IsAuthorizedResult(decision="ALLOW")
        if action_id == "readModelRegistry" and kind in ("User", "Client"):
            return IsAuthorizedResult(decision="ALLOW")
        return IsAuthorizedResult(decision="IMPLICIT_DENY")


# ---------------------------------------------------------------------------
# Fixtures and per-call harness helpers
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
    model_registry_deps.set_vp_client(DeployedCedarSemantics())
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
    content_type: str = "application/json",
) -> Any:
    with mr.caller_injection():
        return mr.call(
            method,
            MR_BASE + path,
            headers=headers,
            json_body=json_body,
            content_type=content_type,
        )


def _assert_tmf_error(result: Any, status: int) -> None:
    assert result.status == status, (
        f"expected {status}, got {result.status}: {result.body}"
    )
    assert isinstance(result.body, dict), result.body
    assert result.body.get("code") == str(status), result.body
    assert result.body.get("reason"), result.body
    assert set(result.body) <= TMF_ERROR_KEYS, result.body
    assert result.headers.get("x-correlation-id")
    assert "x-total-count" not in result.headers
    assert "x-result-count" not in result.headers


def _assert_asyncapi_envelope_shape(
    envelope: dict[str, Any], message_name: str
) -> None:
    """The envelope matches the unchanged AsyncAPI message shape (required
    keys and the consts resolved from contracts/asyncapi/model-registry.yaml)."""
    spec = yaml.safe_load(
        (ROOT / "contracts" / "asyncapi" / "model-registry.yaml").read_text()
    )
    payload = spec["components"]["messages"][message_name]["payload"]
    required = payload["required"]
    for key in required:
        assert key in envelope, f"envelope lacks required property {key!r}"
    assert set(envelope) == set(required), (
        f"envelope keys changed: {sorted(set(envelope) ^ set(required))}"
    )
    properties = payload["properties"]
    assert envelope["specversion"] == properties["specversion"]["const"]
    assert envelope["datacontenttype"] == properties["datacontenttype"]["const"]
    assert envelope["type"] == properties["type"]["const"]
    assert envelope["source"] == properties["source"]["const"]
    assert UUID_RE.fullmatch(str(envelope["id"])), envelope["id"]
    assert envelope["subject"]
    assert envelope["correlationid"]
    data = envelope["data"]
    assert data["eventId"] == envelope["id"]
    assert data["eventType"] == message_name
    assert data["correlationId"] == envelope["correlationid"]


def _assert_seed_admin_role_precondition() -> None:
    """Run task 4.1's seed assertion — the admin row is seeded ``is_system``.

    Fails loudly when the seed task has not landed (the test or the seeded
    system-role assertion is missing) rather than skipping.
    """
    seed_src = ROOT / "infra" / "lambda" / "seed" / "src"
    seed_tests = ROOT / "infra" / "lambda" / "seed" / "tests"
    seed_file = seed_tests / "test_seed.py"
    if not seed_file.exists():
        pytest.fail(
            "the admin system-role seed task (task 4.1) has not landed: "
            "infra/lambda/seed/tests/test_seed.py is missing"
        )
    for directory in (str(seed_tests), str(seed_src)):
        if directory not in sys.path:
            sys.path.insert(0, directory)
    spec = importlib.util.spec_from_file_location(
        "studio_integration_seed_test", seed_file
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assertion = getattr(module, "test_seed_gives_admin_the_admin_system_role", None)
    if assertion is None:
        pytest.fail(
            "the admin system-role seed assertion "
            "(test_seed_gives_admin_the_admin_system_role) is missing — "
            "task 4.1 has not landed"
        )
    try:
        assertion()
    except AssertionError as exc:  # pragma: no cover - failure path
        pytest.fail(f"the seeded admin role is not a system role: {exc}")
    except ImportError as exc:  # pragma: no cover - failure path
        pytest.fail(f"the seed task cannot be imported: {exc}")


# ===========================================================================
# Role definitions: persistence, system role, rename conflict
# ===========================================================================


def test_studio_admin__role_definitions__created_and_updated_role_persist_on_reread() -> (
    None
):
    """A created role and an updated role's name/description persist and
    reappear on re-read; the commands write their audit rows."""
    created = _id_call(
        "POST",
        "/role",
        headers={
            "Idempotency-Key": "key-int-role-create",
            "X-Correlation-Id": "corr-int-role-create",
        },
        json_body={
            "name": "billingClerk",
            "description": "Can read billing-bridge records.",
        },
    )
    assert created.status == 201, created.body
    role_id = created.body["id"]
    assert created.body["name"] == "billingClerk"
    assert created.body["description"] == "Can read billing-bridge records."
    assert created.body.get("isSystem") is not True

    listed = _id_call("GET", "/role?limit=200")
    assert listed.status == 200, listed.body
    by_name = {role["name"]: role for role in listed.body}
    assert "billingClerk" in by_name
    assert by_name["billingClerk"]["id"] == role_id
    assert by_name["billingClerk"]["description"] == "Can read billing-bridge records."

    fetched = _id_call("GET", f"/role/{role_id}")
    assert fetched.status == 200, fetched.body
    assert fetched.body["name"] == "billingClerk"
    assert fetched.body["description"] == "Can read billing-bridge records."

    updated = _id_call(
        "PATCH",
        f"/role/{role_id}",
        headers={
            "Idempotency-Key": "key-int-role-update",
            "X-Correlation-Id": "corr-int-role-update",
        },
        json_body={
            "name": "billingOfficer",
            "description": "Can read billing-bridge and inventory records.",
        },
        content_type="application/merge-patch+json",
    )
    assert updated.status == 200, updated.body
    assert updated.body["name"] == "billingOfficer"
    assert (
        updated.body["description"] == "Can read billing-bridge and inventory records."
    )

    reread = _id_call("GET", f"/role/{role_id}")
    assert reread.status == 200, reread.body
    assert reread.body["name"] == "billingOfficer"
    assert (
        reread.body["description"] == "Can read billing-bridge and inventory records."
    )
    listed_again = _id_call("GET", "/role?limit=200")
    names = {role["name"] for role in listed_again.body}
    assert "billingOfficer" in names
    assert "billingClerk" not in names

    # Both commands wrote platform audit rows in the same transaction, with the
    # server's actor/outcome/correlation id.
    audit_rows = iw.table_rows("identity_audit_entry")
    created_rows = [
        row
        for row in audit_rows
        if row.get("action") == "role.create" and row.get("target") == role_id
    ]
    assert len(created_rows) == 1, created_rows
    assert created_rows[0]["actor"] == "admin-contract-sub"
    assert created_rows[0]["actor_kind"] == "user"
    assert created_rows[0]["outcome"] == "success"
    assert created_rows[0]["correlation_id"] == "corr-int-role-create"
    updated_rows = [
        row
        for row in audit_rows
        if row.get("action") == "role.update" and row.get("target") == role_id
    ]
    assert len(updated_rows) == 1, updated_rows
    assert updated_rows[0]["outcome"] == "success"
    assert updated_rows[0]["correlation_id"] == "corr-int-role-update"


def test_studio_admin__role_definitions__system_role_name_change_is_refused_and_conflict_leaves_one_role() -> (
    None
):
    """A system role's name change is not applied (delivered server); a rename
    conflict 409 leaves the list unchanged with exactly one role per name."""
    # System role: name changes are refused by the server's allowlist; the
    # returned role keeps its name while another mutable field still applies.
    system_patch = _id_call(
        "PATCH",
        f"/role/{iw.ROLE_ADMIN_ID}",
        headers={
            "Idempotency-Key": "key-int-system-role",
            "X-Correlation-Id": "corr-int-system-role",
        },
        json_body={"name": "renamedAdmin", "description": "Platform administrator."},
        content_type="application/merge-patch+json",
    )
    assert system_patch.status == 200, system_patch.body
    assert system_patch.body["name"] == "admin", "a system role name must not change"
    assert system_patch.body["description"] == "Platform administrator."
    name_only = _id_call(
        "PATCH",
        f"/role/{iw.ROLE_ADMIN_ID}",
        headers={"Idempotency-Key": "key-int-system-role-name-only"},
        json_body={"name": "anotherName"},
        content_type="application/merge-patch+json",
    )
    assert name_only.status == 200, name_only.body
    assert name_only.body["name"] == "admin"
    reread_admin = _id_call("GET", f"/role/{iw.ROLE_ADMIN_ID}")
    assert reread_admin.body["name"] == "admin"
    assert reread_admin.body["isSystem"] is True

    # Rename conflict: roles billingClerk and billingOfficer exist; renaming
    # billingClerk to billingOfficer is the server's 409 and leaves one row
    # named billingClerk and one named billingOfficer.
    clerk = _id_call(
        "POST",
        "/role",
        headers={"Idempotency-Key": "key-int-conflict-clerk"},
        json_body={
            "name": "billingClerk",
            "description": "Can read billing-bridge records.",
        },
    )
    assert clerk.status == 201, clerk.body
    officer = _id_call(
        "POST",
        "/role",
        headers={"Idempotency-Key": "key-int-conflict-officer"},
        json_body={"name": "billingOfficer", "description": "Existing officer role."},
    )
    assert officer.status == 201, officer.body

    # The in-memory DSQL fake has no unique constraint, so the server's
    # UniqueViolation -> 409 mapping is exercised by injecting the 23505 on the
    # rename UPDATE (the fake's documented once-only fault injection).
    iw.dsql().inject_unique_violation("UPDATE identity_role SET name")
    conflict = _id_call(
        "PATCH",
        f"/role/{clerk.body['id']}",
        headers={
            "Idempotency-Key": "key-int-conflict-rename",
            "X-Correlation-Id": "corr-int-conflict",
        },
        json_body={"name": "billingOfficer"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(conflict, 409)
    assert conflict.headers["x-correlation-id"] == "corr-int-conflict"

    after = _id_call("GET", "/role?limit=200")
    assert after.status == 200, after.body
    names = [role["name"] for role in after.body]
    assert names.count("billingClerk") == 1, names
    assert names.count("billingOfficer") == 1, names
    clerk_after = _id_call("GET", f"/role/{clerk.body['id']}")
    assert clerk_after.body["name"] == "billingClerk", (
        "the conflicting rename must not apply"
    )


# ===========================================================================
# Model registry: persistence, resolution, events and audit
# ===========================================================================


def test_studio_admin__model_registry__profile_create_edit_state_test_binding_persist_on_reread() -> (
    None
):
    """Profile create/edit, activate/deactivate, connectivity test result and
    bind/rebind persist and reappear on re-read."""
    # Create slowpoke -> 201, active, re-read on list.
    created = _mr_call(
        "POST",
        "/modelProfile",
        headers={
            "Idempotency-Key": "key-int-profile-create",
            "X-Correlation-Id": "corr-int-profile-create",
        },
        json_body=SLOWPOKE_CREATE,
    )
    assert created.status == 201, created.body
    assert created.body["name"] == "slowpoke"
    assert created.body["state"] == "active"
    assert created.body["provider"] == "vllm"
    assert created.body["baseUrl"] == "https://vllm.example.test/v1"
    assert created.body["modelId"] == "llama-3"
    assert created.body["timeoutSeconds"] == 90
    assert created.body["maxTokens"] == 2048
    assert created.body.get("fallbackProfileName") is None
    slowpoke_id = created.body["id"]

    listed = _mr_call("GET", "/modelProfile?limit=200")
    assert listed.status == 200, listed.body
    names = {profile["name"] for profile in listed.body}
    assert "slowpoke" in names
    assert {
        profile["id"] for profile in listed.body if profile["name"] == "slowpoke"
    } == {slowpoke_id}

    # Connectivity test for fast: healthy, tested profile named, configuration
    # unchanged after the probe.
    before_test = _mr_call("GET", f"/modelProfile/{mr.FAST_ID}")
    assert before_test.status == 200, before_test.body
    test_result = _mr_call("POST", f"/modelProfile/{mr.FAST_ID}/test")
    assert test_result.status == 200, test_result.body
    assert test_result.body["status"] == "healthy"
    assert test_result.body["profile"]["id"] == str(mr.FAST_ID)
    assert test_result.body["testedAt"]
    after_test = _mr_call("GET", f"/modelProfile/{mr.FAST_ID}")
    assert after_test.body == before_test.body, (
        "the connectivity test must not change the profile"
    )

    # Edit fast's model identifier and secret reference; every other field is
    # unchanged and the edit reappears on re-read.
    edited = _mr_call(
        "PATCH",
        f"/modelProfile/{mr.FAST_ID}",
        headers={
            "Idempotency-Key": "key-int-profile-edit",
            "X-Correlation-Id": "corr-int-profile-edit",
        },
        json_body={
            "modelId": "claude-3-5-sonnet-20241022",
            "secretReference": "galaxy-model-sec-new",
        },
        content_type="application/merge-patch+json",
    )
    assert edited.status == 200, edited.body
    assert edited.body["modelId"] == "claude-3-5-sonnet-20241022"
    assert edited.body["secretReference"] == "galaxy-model-sec-new"
    assert edited.body["provider"] == before_test.body["provider"]
    assert edited.body["baseUrl"] == before_test.body["baseUrl"]
    assert edited.body["authType"] == before_test.body["authType"]
    assert edited.body["timeoutSeconds"] == before_test.body["timeoutSeconds"]
    assert edited.body["maxTokens"] == before_test.body["maxTokens"]
    assert edited.body["state"] == before_test.body["state"]
    reread_fast = _mr_call("GET", f"/modelProfile/{mr.FAST_ID}")
    assert reread_fast.body["modelId"] == "claude-3-5-sonnet-20241022"
    assert reread_fast.body["secretReference"] == "galaxy-model-sec-new"

    # Deactivate then activate: each transition persists and reappears.
    deactivated = _mr_call(
        "POST",
        f"/modelProfile/{mr.FAST_ID}/deactivate",
        headers={
            "Idempotency-Key": "key-int-profile-deactivate",
            "X-Correlation-Id": "corr-int-deactivate",
        },
    )
    assert deactivated.status == 200, deactivated.body
    assert deactivated.body["state"] == "inactive"
    reread_inactive = _mr_call("GET", f"/modelProfile/{mr.FAST_ID}")
    assert reread_inactive.body["state"] == "inactive"
    activated = _mr_call(
        "POST",
        f"/modelProfile/{mr.FAST_ID}/activate",
        headers={
            "Idempotency-Key": "key-int-profile-activate",
            "X-Correlation-Id": "corr-int-activate",
        },
    )
    assert activated.status == 200, activated.body
    assert activated.body["state"] == "active"
    reread_active = _mr_call("GET", f"/modelProfile/{mr.FAST_ID}")
    assert reread_active.body["state"] == "active"

    # Bind an unbound agent, then rebind order-intake; both reappear on re-read.
    bound = _mr_call(
        "POST",
        "/agentModelBinding",
        headers={
            "Idempotency-Key": "key-int-binding-create",
            "X-Correlation-Id": "corr-int-binding-create",
        },
        json_body={"agent": "catalog-design", "profileName": "reasoning"},
    )
    assert bound.status == 201, bound.body
    assert bound.body["agent"] == "catalog-design"
    assert bound.body["profileName"] == "reasoning"
    bindings = _mr_call("GET", "/agentModelBinding?limit=200")
    assert bindings.status == 200, bindings.body
    by_agent = {binding["agent"]: binding for binding in bindings.body}
    assert by_agent["catalog-design"]["profileName"] == "reasoning"
    assert by_agent["order-intake"]["profileName"] == "reasoning"

    rebound = _mr_call(
        "PATCH",
        f"/agentModelBinding/{mr.BINDING_ID}",
        headers={
            "Idempotency-Key": "key-int-binding-rebind",
            "X-Correlation-Id": "corr-int-binding-rebind",
        },
        json_body={"profileName": "fast"},
        content_type="application/merge-patch+json",
    )
    assert rebound.status == 200, rebound.body
    assert rebound.body["profileName"] == "fast"
    assert rebound.body["agent"] == "order-intake"
    bindings_after = _mr_call("GET", "/agentModelBinding?limit=200")
    by_agent_after = {binding["agent"]: binding for binding in bindings_after.body}
    assert by_agent_after["order-intake"]["profileName"] == "fast"
    assert len([b for b in bindings_after.body if b["agent"] == "order-intake"]) == 1


def test_studio_admin__model_registry__rebind_visible_to_next_resolution_with_no_deploy() -> (
    None
):
    """The rebind of order-intake from reasoning to fast is visible to the next
    profile resolution (returns fast's configuration) with no deploy, announces
    AgentModelBindingChangeEvent with old and new profile names."""
    rebound = _mr_call(
        "PATCH",
        f"/agentModelBinding/{mr.BINDING_ID}",
        headers={
            "Idempotency-Key": "key-int-resolution-rebind",
            "X-Correlation-Id": "corr-int-resolution-rebind",
        },
        json_body={"profileName": "fast"},
        content_type="application/merge-patch+json",
    )
    assert rebound.status == 200, rebound.body
    assert rebound.body["profileName"] == "fast"

    # The binding the runtime reads next now names fast.
    lookup = _mr_call("GET", "/agentModelBinding?agent=order-intake")
    assert lookup.status == 200, lookup.body
    assert len(lookup.body) == 1
    assert lookup.body[0]["profileName"] == "fast"
    assert lookup.body[0]["agent"] == "order-intake"

    # The next resolution returns fast's configuration (not reasoning's), with
    # no deployment in between — the delivered resolution endpoint answers from
    # the same registry state.
    resolved = _mr_call("GET", "/modelProfileResolution/fast")
    assert resolved.status == 200, resolved.body
    fast_profile = _mr_call("GET", f"/modelProfile/{mr.FAST_ID}").body
    assert resolved.body["profileName"] == "fast"
    assert resolved.body["provider"] == fast_profile["provider"] == "anthropic"
    assert (
        resolved.body["baseUrl"]
        == fast_profile["baseUrl"]
        == "https://api.anthropic.com"
    )
    assert (
        resolved.body["modelId"]
        == fast_profile["modelId"]
        == "claude-3-5-haiku-20241022"
    )
    assert resolved.body["secretReference"] == fast_profile["secretReference"]
    assert resolved.body["timeoutSeconds"] == fast_profile["timeoutSeconds"] == 30
    assert resolved.body["maxTokens"] == fast_profile["maxTokens"] == 2048
    assert resolved.body["fallbackProfileName"] is None
    assert resolved.body["resolvedAt"]

    # reasoning still resolves to its own (unchanged) configuration.
    reasoning_resolved = _mr_call("GET", "/modelProfileResolution/reasoning")
    assert reasoning_resolved.status == 200
    assert reasoning_resolved.body["profileName"] == "reasoning"
    assert reasoning_resolved.body["fallbackProfileName"] == "fast"

    # The rebind announced its event: agent, previous (reasoning) and new (fast).
    envelopes = [
        e
        for e in mr.published_envelopes()
        if e["type"].endswith("AgentModelBindingChangeEvent")
    ]
    assert len(envelopes) == 1, [e["type"] for e in mr.published_envelopes()]
    envelope = envelopes[0]
    _assert_asyncapi_envelope_shape(envelope, "AgentModelBindingChangeEvent")
    assert envelope["subject"] == str(mr.BINDING_ID)
    assert envelope["correlationid"] == "corr-int-resolution-rebind"
    binding_event = envelope["data"]["event"]["agentModelBinding"]
    assert binding_event["agent"] == "order-intake"
    assert binding_event["previousProfileName"] == "reasoning"
    assert binding_event["profileName"] == "fast"
    assert binding_event["changeType"] == "rebound"
    assert binding_event["actor"] == "admin-contract-sub"


def test_studio_admin__commands__duplicate_submission_with_same_key_applies_once() -> (
    None
):
    """A duplicate submission with the same Idempotency-Key returns the original
    result and applies the change once."""
    # identity-access: the idempotency gateway replays the stored original for
    # the same key — identical status/body, one role row.
    first = _id_call(
        "POST",
        "/role",
        headers={
            "Idempotency-Key": "key-int-dup-role",
            "X-Correlation-Id": "corr-int-dup-1",
        },
        json_body={
            "name": "billingClerk",
            "description": "Can read billing-bridge records.",
        },
    )
    assert first.status == 201, first.body
    second = _id_call(
        "POST",
        "/role",
        headers={
            "Idempotency-Key": "key-int-dup-role",
            "X-Correlation-Id": "corr-int-dup-2",
        },
        json_body={
            "name": "billingClerk",
            "description": "Can read billing-bridge records.",
        },
    )
    assert second.status == first.status == 201, second.body
    assert second.body == first.body, (
        "a duplicate submission returns the original result"
    )
    clerk_rows = [
        r for r in iw.table_rows("identity_role") if r.get("name") == "billingClerk"
    ]
    assert len(clerk_rows) == 1, "the role must be created exactly once"

    # identity-access PATCH replay: same key returns the original body and the
    # role is not updated a second time.
    role_id = first.body["id"]
    patch_first = _id_call(
        "PATCH",
        f"/role/{role_id}",
        headers={"Idempotency-Key": "key-int-dup-role-patch"},
        json_body={"description": "Updated once."},
        content_type="application/merge-patch+json",
    )
    assert patch_first.status == 200, patch_first.body
    patch_second = _id_call(
        "PATCH",
        f"/role/{role_id}",
        headers={"Idempotency-Key": "key-int-dup-role-patch"},
        json_body={"description": "Updated once."},
        content_type="application/merge-patch+json",
    )
    assert patch_second.status == 200, patch_second.body
    assert patch_second.body == patch_first.body
    assert _id_call("GET", f"/role/{role_id}").body["description"] == "Updated once."

    # model-registry has no idempotency gateway (D4): the natural-key unique
    # constraint is the no-duplicate guarantee. A duplicate profile create
    # with the same key answers the server's 409 and stores no second record.
    created = _mr_call(
        "POST",
        "/modelProfile",
        headers={"Idempotency-Key": "key-int-dup-profile"},
        json_body=SLOWPOKE_CREATE,
    )
    assert created.status == 201, created.body
    duplicate = _mr_call(
        "POST",
        "/modelProfile",
        headers={"Idempotency-Key": "key-int-dup-profile"},
        json_body=SLOWPOKE_CREATE,
    )
    _assert_tmf_error(duplicate, 409)
    assert duplicate.body["reason"] == "Conflict"
    assert duplicate.body.get("message"), "the duplicate refusal names the profile"
    slowpoke_rows = [
        r
        for r in mr.dsql().tables.get("model_registry_profile", [])
        if r.get("name") == "slowpoke"
    ]
    assert len(slowpoke_rows) == 1

    # Rebinding with the same key and body twice leaves the binding applied
    # once: both answers are 200 with order-intake bound to fast.
    rebind_headers = {
        "Idempotency-Key": "key-int-dup-rebind",
        "Content-Type": "application/merge-patch+json",
    }
    rebind_one = _mr_call(
        "PATCH",
        f"/agentModelBinding/{mr.BINDING_ID}",
        headers=rebind_headers,
        json_body={"profileName": "fast"},
        content_type="application/merge-patch+json",
    )
    rebind_two = _mr_call(
        "PATCH",
        f"/agentModelBinding/{mr.BINDING_ID}",
        headers=rebind_headers,
        json_body={"profileName": "fast"},
        content_type="application/merge-patch+json",
    )
    assert rebind_one.status == rebind_two.status == 200
    assert rebind_two.body["profileName"] == "fast"
    assert (
        len(
            [
                b
                for b in _mr_call("GET", "/agentModelBinding?limit=200").body
                if b["agent"] == "order-intake"
            ]
        )
        == 1
    )
    assert (
        _mr_call("GET", "/agentModelBinding?agent=order-intake").body[0]["profileName"]
        == "fast"
    )


def test_studio_admin__commands__write_audit_entries_with_changed_fields_and_announce_unchanged_event_shape() -> (
    None
):
    """Role/profile/binding commands write their audit entries (registry audit
    with the changed field's old and new values) and announce the two
    model-registry events with the unchanged CloudEvents shape."""
    # Role command -> platform audit row.
    role = _id_call(
        "POST",
        "/role",
        headers={
            "Idempotency-Key": "key-int-audit-role",
            "X-Correlation-Id": "corr-int-audit-role",
        },
        json_body={
            "name": "billingClerk",
            "description": "Can read billing-bridge records.",
        },
    )
    assert role.status == 201, role.body
    role_audit = [
        row
        for row in iw.table_rows("identity_audit_entry")
        if row.get("action") == "role.create" and row.get("target") == role.body["id"]
    ]
    assert len(role_audit) == 1, role_audit
    assert role_audit[0]["actor"] == "admin-contract-sub"
    assert role_audit[0]["outcome"] == "success"
    assert role_audit[0]["correlation_id"] == "corr-int-audit-role"

    # Profile create -> registry audit (profile.create) + ModelProfileStateChangeEvent.
    profile = _mr_call(
        "POST",
        "/modelProfile",
        headers={
            "Idempotency-Key": "key-int-audit-profile",
            "X-Correlation-Id": "corr-int-audit-profile",
        },
        json_body=SLOWPOKE_CREATE,
    )
    assert profile.status == 201, profile.body
    profile_id = profile.body["id"]

    # Profile update -> registry audit records the changed field old -> new
    # (and a secretReference change records the reference identifiers only).
    rotated_ref = (
        "arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-rotated"
    )
    updated = _mr_call(
        "PATCH",
        f"/modelProfile/{mr.REASONING_ID}",
        headers={
            "Idempotency-Key": "key-int-audit-update",
            "X-Correlation-Id": "corr-int-audit-update",
        },
        json_body={"modelId": "gpt-4o-mini", "secretReference": rotated_ref},
        content_type="application/merge-patch+json",
    )
    assert updated.status == 200, updated.body
    assert updated.body["modelId"] == "gpt-4o-mini"
    assert updated.body["secretReference"] == rotated_ref

    # Deactivate fast -> registry audit state active -> inactive + event.
    deactivated = _mr_call(
        "POST",
        f"/modelProfile/{mr.FAST_ID}/deactivate",
        headers={
            "Idempotency-Key": "key-int-audit-deactivate",
            "X-Correlation-Id": "corr-int-audit-deactivate",
        },
    )
    assert deactivated.status == 200, deactivated.body

    # Binding create -> registry audit binding.create + event.
    bound = _mr_call(
        "POST",
        "/agentModelBinding",
        headers={
            "Idempotency-Key": "key-int-audit-bind",
            "X-Correlation-Id": "corr-int-audit-bind",
        },
        json_body={"agent": "catalog-design", "profileName": "reasoning"},
    )
    assert bound.status == 201, bound.body

    # Rebind -> registry audit binding.rebind with profileName reasoning -> fast + event.
    rebound = _mr_call(
        "PATCH",
        f"/agentModelBinding/{mr.BINDING_ID}",
        headers={
            "Idempotency-Key": "key-int-audit-rebind",
            "X-Correlation-Id": "corr-int-audit-rebind",
        },
        json_body={"profileName": "fast"},
        content_type="application/merge-patch+json",
    )
    assert rebound.status == 200, rebound.body

    audit_page = _mr_call("GET", "/registryAuditEntry?limit=200")
    assert audit_page.status == 200, audit_page.body
    entries = audit_page.body
    assert len(entries) >= 5, [entry["action"] for entry in entries]

    def _find(action: str, target_id: str) -> dict[str, Any]:
        matches = [
            e for e in entries if e["action"] == action and e["targetId"] == target_id
        ]
        assert matches, f"no {action} audit entry for {target_id}"
        return matches[0]

    create_entry = _find("profile.create", profile_id)
    assert create_entry["targetType"] == "modelProfile"
    assert create_entry["targetName"] == "slowpoke"
    assert create_entry["actor"] == "admin-contract-sub"
    assert create_entry["actorKind"] == "user"
    assert create_entry["correlationId"] == "corr-int-audit-profile"
    assert create_entry["createdAt"]
    name_change = next(c for c in create_entry["changedFields"] if c["field"] == "name")
    assert name_change["oldValue"] is None
    assert name_change["newValue"] == "slowpoke"

    update_entry = _find("profile.update", str(mr.REASONING_ID))
    assert update_entry["correlationId"] == "corr-int-audit-update"
    changes = {c["field"]: c for c in update_entry["changedFields"]}
    assert changes["modelId"]["oldValue"] == "gpt-4o"
    assert changes["modelId"]["newValue"] == "gpt-4o-mini"
    assert changes["secretReference"]["oldValue"] == mr.REASONING_SECRET
    assert changes["secretReference"]["newValue"] == rotated_ref

    deactivate_entry = _find("profile.deactivate", str(mr.FAST_ID))
    assert deactivate_entry["correlationId"] == "corr-int-audit-deactivate"
    state_change = next(
        c for c in deactivate_entry["changedFields"] if c["field"] == "state"
    )
    assert state_change["oldValue"] == "active"
    assert state_change["newValue"] == "inactive"

    bind_entry = _find("binding.create", bound.body["id"])
    assert bind_entry["targetType"] == "agentModelBinding"
    assert bind_entry["targetName"] == "catalog-design"
    bind_change = next(
        c for c in bind_entry["changedFields"] if c["field"] == "profileName"
    )
    assert bind_change["oldValue"] is None
    assert bind_change["newValue"] == "reasoning"

    rebind_entry = _find("binding.rebind", str(mr.BINDING_ID))
    assert rebind_entry["targetName"] == "order-intake"
    assert rebind_entry["correlationId"] == "corr-int-audit-rebind"
    rebind_change = next(
        c for c in rebind_entry["changedFields"] if c["field"] == "profileName"
    )
    assert rebind_change["oldValue"] == "reasoning"
    assert rebind_change["newValue"] == "fast"

    # Events announced with the unchanged AsyncAPI shape.
    envelopes = mr.published_envelopes()
    profile_events = [
        e for e in envelopes if e["type"].endswith("ModelProfileStateChangeEvent")
    ]
    binding_events = [
        e for e in envelopes if e["type"].endswith("AgentModelBindingChangeEvent")
    ]
    assert len(profile_events) == 3, [e["subject"] for e in profile_events]
    assert len(binding_events) == 2, [e["subject"] for e in binding_events]
    for envelope in envelopes:
        message_name = envelope["type"].rsplit(".", 1)[-1]
        _assert_asyncapi_envelope_shape(envelope, message_name)

    by_subject_change = {
        (
            envelope["subject"],
            envelope["data"]["event"]["modelProfile"]["changeType"]
            if "modelProfile" in envelope["data"]["event"]
            else envelope["data"]["event"]["agentModelBinding"]["changeType"],
        ): envelope
        for envelope in envelopes
    }
    created_event = by_subject_change[(profile_id, "created")]
    assert created_event["correlationid"] == "corr-int-audit-profile"
    assert created_event["data"]["event"]["modelProfile"]["name"] == "slowpoke"
    assert created_event["data"]["event"]["modelProfile"]["state"] == "active"
    assert (
        created_event["data"]["event"]["modelProfile"]["actor"] == "admin-contract-sub"
    )

    updated_event = by_subject_change[(str(mr.REASONING_ID), "updated")]
    assert updated_event["correlationid"] == "corr-int-audit-update"
    assert updated_event["data"]["event"]["modelProfile"]["name"] == "reasoning"

    deactivated_event = by_subject_change[(str(mr.FAST_ID), "deactivated")]
    assert deactivated_event["correlationid"] == "corr-int-audit-deactivate"
    assert deactivated_event["data"]["event"]["modelProfile"]["state"] == "inactive"

    bound_event = by_subject_change[(bound.body["id"], "created")]
    assert bound_event["correlationid"] == "corr-int-audit-bind"
    bound_body = bound_event["data"]["event"]["agentModelBinding"]
    assert bound_body["agent"] == "catalog-design"
    assert bound_body["previousProfileName"] is None
    assert bound_body["profileName"] == "reasoning"

    rebound_event = by_subject_change[(str(mr.BINDING_ID), "rebound")]
    assert rebound_event["correlationid"] == "corr-int-audit-rebind"
    rebound_body = rebound_event["data"]["event"]["agentModelBinding"]
    assert rebound_body["agent"] == "order-intake"
    assert rebound_body["previousProfileName"] == "reasoning"
    assert rebound_body["profileName"] == "fast"


# ===========================================================================
# Access decisions, filters, seed precondition
# ===========================================================================


def _table_snapshot_mr() -> dict[str, list[dict[str, Any]]]:
    conn = mr.dsql()
    return {
        table: [dict(row) for row in rows]
        for table, rows in conn.tables.items()
        if table.startswith("model_registry_")
    }


def test_studio_admin__access__non_admin_refused_with_no_data_and_new_token_flips_decision() -> (
    None
):
    """A non-admin caller is refused 403 with no data and no change (server
    decision); an access change with a new token flips the server decision."""
    # Snapshot the state the refusals must not alter.
    mr_before = _table_snapshot_mr()
    envelopes_before = len(mr.published_envelopes())
    provider_calls_before = len(mr.probe_transport().calls)
    secret_value_calls_before = len(mr.secrets_client().value_calls)
    role_rows_before = list(iw.table_rows("identity_role"))

    # Non-admin caller (no admin role) on both components.
    iw.set_caller(iw.PLAIN_USER_CALLER)
    mr.set_caller(mr.NONADMIN_CALLER)

    identity_attempts = [
        ("GET", "/role?limit=200", None),
        ("GET", f"/role/{iw.ROLE_ADMIN_ID}", None),
        ("POST", "/role", {"name": "shouldNotExist"}),
        ("PATCH", f"/role/{iw.ROLE_ADMIN_ID}", {"description": "denied"}),
        ("GET", "/auditEntry?limit=200", None),
        ("GET", f"/auditEntry/{iw.AUDIT_ID}", None),
    ]
    for method, path, body in identity_attempts:
        headers = {"X-Correlation-Id": "corr-int-nonadmin-id"}
        if method in ("POST", "PATCH"):
            headers["Idempotency-Key"] = f"key-int-nonadmin-id-{method}-{path}"
        result = _id_call(
            method,
            path,
            headers=headers,
            json_body=body,
            content_type="application/merge-patch+json"
            if method == "PATCH"
            else "application/json",
        )
        _assert_tmf_error(result, 403)
        assert result.body["reason"] == "Forbidden"

    fast_id = str(mr.FAST_ID)
    # Note: GET /modelProfile and GET /agentModelBinding are authenticated reads
    # in the delivered contract (accepted residual TM-3/R1), so they are not in
    # the refusal list; every admin-only operation is.
    registry_attempts = [
        ("POST", "/modelProfile", SLOWPOKE_CREATE),
        ("PATCH", f"/modelProfile/{mr.REASONING_ID}", {"modelId": "denied-model"}),
        ("POST", f"/modelProfile/{mr.OFF_ID}/activate", None),
        ("POST", f"/modelProfile/{fast_id}/deactivate", None),
        ("POST", f"/modelProfile/{fast_id}/test", None),
        (
            "POST",
            "/agentModelBinding",
            {"agent": "should-not-bind", "profileName": "reasoning"},
        ),
        ("PATCH", f"/agentModelBinding/{mr.BINDING_ID}", {"profileName": "fast"}),
        ("GET", "/registryAuditEntry?limit=200", None),
        ("GET", f"/registryAuditEntry/{mr.AUDIT_ID}", None),
    ]
    for method, path, body in registry_attempts:
        headers = {"X-Correlation-Id": "corr-int-nonadmin-mr"}
        if method in ("POST", "PATCH"):
            headers["Idempotency-Key"] = f"key-int-nonadmin-mr-{method}-{path}"
        result = _mr_call(
            method,
            path,
            headers=headers,
            json_body=body,
            content_type="application/merge-patch+json"
            if method == "PATCH"
            else "application/json",
        )
        _assert_tmf_error(result, 403)
        assert result.body["reason"] == "Forbidden"

    # No data and no change: tables, events, provider calls and secret reads are
    # untouched; no new identity role; the non-admin's 403s only add denied
    # audit rows.
    assert _table_snapshot_mr() == mr_before
    assert len(mr.published_envelopes()) == envelopes_before
    assert len(mr.probe_transport().calls) == provider_calls_before
    assert len(mr.secrets_client().value_calls) == secret_value_calls_before
    assert list(iw.table_rows("identity_role")) == role_rows_before
    denied_identity = [
        row
        for row in iw.table_rows("identity_audit_entry")
        if row.get("action") == "request.denied"
        and row.get("actor") == iw.PLAIN_USER_CALLER.subject
    ]
    assert len(denied_identity) == len(identity_attempts)
    assert all(row["outcome"] == "denied" for row in denied_identity)

    # An access change with a new token flips the server decision: the admin
    # caller (new token) is allowed the same operations.
    iw.set_caller(iw.ADMIN_CALLER)
    mr.set_caller(mr.ADMIN_CALLER)
    roles_ok = _id_call("GET", "/role?limit=200")
    assert roles_ok.status == 200, roles_ok.body
    assert any(role["name"] == "admin" for role in roles_ok.body)
    audit_ok = _id_call("GET", "/auditEntry?limit=200")
    assert audit_ok.status == 200, audit_ok.body
    profile_ok = _mr_call(
        "POST",
        "/modelProfile",
        headers={"Idempotency-Key": "key-int-flip-create"},
        json_body=SLOWPOKE_CREATE,
    )
    assert profile_ok.status == 201, profile_ok.body
    test_ok = _mr_call("POST", f"/modelProfile/{mr.FAST_ID}/test")
    assert test_ok.status == 200, test_ok.body
    bindings_ok = _mr_call(
        "PATCH",
        f"/agentModelBinding/{mr.BINDING_ID}",
        headers={"Idempotency-Key": "key-int-flip-rebind"},
        json_body={"profileName": "fast"},
        content_type="application/merge-patch+json",
    )
    assert bindings_ok.status == 200, bindings_ok.body
    registry_audit_ok = _mr_call("GET", "/registryAuditEntry?limit=200")
    assert registry_audit_ok.status == 200, registry_audit_ok.body
    assert any(entry["action"] == "binding.rebind" for entry in registry_audit_ok.body)

    # Flipping back (a token without the admin role) denies again.
    iw.set_caller(iw.PLAIN_USER_CALLER)
    mr.set_caller(mr.NONADMIN_CALLER)
    _assert_tmf_error(_id_call("GET", "/role?limit=200"), 403)
    _assert_tmf_error(
        _mr_call(
            "PATCH",
            f"/agentModelBinding/{mr.BINDING_ID}",
            headers={"Idempotency-Key": "key-int-flip-back"},
            json_body={"profileName": "reasoning"},
            content_type="application/merge-patch+json",
        ),
        403,
    )


def test_studio_admin__audit__filters_narrow_the_read() -> None:
    """The audit filters narrow the read: actor, action, outcome and the
    creation-time window (platform audit), and action/targetType (registry
    audit); newest first; opening one entry returns its full record."""
    e2_id = uuid.UUID("d5a1b2c3-0000-4000-8000-000000000002")
    e1_id = uuid.UUID("d5a1b2c3-0000-4000-8000-000000000003")
    e3_id = uuid.UUID("d5a1b2c3-0000-4000-8000-000000000004")
    iw.dsql().seed(
        "identity_audit_entry",
        [
            {
                "id": e2_id,
                "actor": "admin-sub",
                "actor_kind": "user",
                "action": "role.create",
                "target": "target-2",
                "outcome": "success",
                "correlation_id": "corr-b-2",
                "created_at": datetime(2026, 12, 4, 10, 10, 0, tzinfo=UTC),
            },
            {
                "id": e1_id,
                "actor": "pm-1",
                "actor_kind": "user",
                "action": "request.denied",
                "target": "customer-b",
                "outcome": "denied",
                "correlation_id": "corr-a-1",
                "created_at": datetime(2026, 12, 4, 10, 0, 30, tzinfo=UTC),
            },
            {
                "id": e3_id,
                "actor": "admin-sub",
                "actor_kind": "user",
                "action": "role.update",
                "target": "target-3",
                "outcome": "failed",
                "correlation_id": "corr-c-3",
                "created_at": datetime(2026, 12, 5, 9, 0, 0, tzinfo=UTC),
            },
        ],
    )

    all_entries = _id_call("GET", "/auditEntry?limit=200")
    assert all_entries.status == 200, all_entries.body
    ids_in_order = [entry["id"] for entry in all_entries.body]
    assert ids_in_order.index(str(e3_id)) < ids_in_order.index(str(e2_id))
    assert ids_in_order.index(str(e2_id)) < ids_in_order.index(str(e1_id))

    denied_only = _id_call("GET", "/auditEntry?limit=200&outcome=denied")
    assert denied_only.status == 200, denied_only.body
    assert [entry["id"] for entry in denied_only.body] == [str(e1_id)]
    assert denied_only.body[0]["outcome"] == "denied"
    assert int(denied_only.headers["x-total-count"]) == 1

    actor_only = _id_call("GET", "/auditEntry?limit=200&actor=pm-1")
    assert actor_only.status == 200, actor_only.body
    assert [entry["id"] for entry in actor_only.body] == [str(e1_id)]
    assert all(entry["actor"] == "pm-1" for entry in actor_only.body)

    action_only = _id_call("GET", "/auditEntry?limit=200&action=assignment.create")
    assert action_only.status == 200, action_only.body
    assert all(entry["action"] == "assignment.create" for entry in action_only.body)
    assert action_only.body[0]["id"] == str(iw.AUDIT_ID)

    window = {
        "limit": 200,
        "createdFrom": "2026-12-04T10:05:00Z",
        "createdTo": "2026-12-04T10:15:00Z",
    }
    from urllib.parse import urlencode

    windowed = _id_call("GET", "/auditEntry?" + urlencode(window))
    assert windowed.status == 200, windowed.body
    assert [entry["id"] for entry in windowed.body] == [str(e2_id)]
    assert windowed.body[0]["createdAt"].startswith("2026-12-04T10:10:00")

    detail = _id_call("GET", f"/auditEntry/{e2_id}")
    assert detail.status == 200, detail.body
    assert detail.body["actor"] == "admin-sub"
    assert detail.body["actorKind"] == "user"
    assert detail.body["action"] == "role.create"
    assert detail.body["target"] == "target-2"
    assert detail.body["outcome"] == "success"
    assert detail.body["correlationId"] == "corr-b-2"
    assert detail.body["createdAt"].startswith("2026-12-04T10:10:00")

    # Registry audit filters narrow the read: run a profile edit and a rebind,
    # then filter by action / targetType.
    assert (
        _mr_call(
            "PATCH",
            f"/modelProfile/{mr.REASONING_ID}",
            headers={"Idempotency-Key": "key-int-filter-profile"},
            json_body={"modelId": "gpt-4o-mini"},
            content_type="application/merge-patch+json",
        ).status
        == 200
    )
    assert (
        _mr_call(
            "PATCH",
            f"/agentModelBinding/{mr.BINDING_ID}",
            headers={"Idempotency-Key": "key-int-filter-rebind"},
            json_body={"profileName": "fast"},
            content_type="application/merge-patch+json",
        ).status
        == 200
    )

    rebinds = _mr_call("GET", "/registryAuditEntry?limit=200&action=binding.rebind")
    assert rebinds.status == 200, rebinds.body
    assert rebinds.body and all(
        entry["action"] == "binding.rebind" for entry in rebinds.body
    )
    assert {entry["targetName"] for entry in rebinds.body} == {"order-intake"}
    assert rebinds.body[0]["changedFields"][0]["field"] == "profileName"
    assert rebinds.body[0]["changedFields"][0]["newValue"] == "fast"

    profile_changes = _mr_call(
        "GET", "/registryAuditEntry?limit=200&targetType=modelProfile"
    )
    assert profile_changes.status == 200, profile_changes.body
    assert profile_changes.body and all(
        entry["targetType"] == "modelProfile" for entry in profile_changes.body
    )
    assert all(entry["action"] != "binding.rebind" for entry in profile_changes.body)

    bad_filter = _mr_call("GET", "/registryAuditEntry?limit=200&targetType=unknownType")
    _assert_tmf_error(bad_filter, 400)
    assert bad_filter.body["reason"] == "InvalidInput"


def test_studio_admin__seed__admin_role_is_a_system_role_precondition() -> None:
    """The seeded ``admin`` role is a system role: task 4.1's seed assertion
    passes (failing loudly if the seed task has not landed), and the
    Role definitions list shows ``admin`` with the server's isSystem flag."""
    _assert_seed_admin_role_precondition()

    roles = _id_call("GET", "/role?limit=200")
    assert roles.status == 200, roles.body
    admin_roles = [role for role in roles.body if role["name"] == "admin"]
    assert len(admin_roles) == 1, admin_roles
    assert admin_roles[0].get("isSystem") is True, (
        "the seeded admin role must be a system role (isSystem = true)"
    )

    # The seed writes the canonical description (task 4.1) — assert the source
    # of truth carries it, so the Role definitions list and the seed agree.
    seed_source = (
        ROOT / "infra" / "lambda" / "seed" / "src" / "galaxy_seed" / "seed.py"
    ).read_text()
    assert ADMIN_ROLE_TEXT in seed_source
