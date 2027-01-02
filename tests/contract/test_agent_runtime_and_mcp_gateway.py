"""Contract tests for `add-agent-runtime-and-mcp-gateway` (tasks 7.1 and 7.2).

Task 7.1 of `add-agent-runtime-and-mcp-gateway` — the independent contract
suite for the agent runtime and the MCP gateway:

* *(a) generated target schema* — the generator CLI
  (`infra/lib/agent-runtime/generate-target-specs.ts`) run as a subprocess
  from the repository root emits exactly the four allowlisted tools across
  the two targets: descriptions carry the contract summary/description, input
  schemas match the contract parameters, `operationId` = tool name
  (`list_my_notifications` override), `servers[0].url` equals the endpoint
  argument, unlisted operations are absent, a mutated contract changes the
  emitted schema and an allowlist entry naming a non-existent operation fails
  synthesis naming it;
* *(b) allowlist change adds a tool without code change* — the same generator
  code path with `listReferenceData` added to the allowlist emits a fourth
  catalog tool against the real contract;
* *(c) gateway/component round trip without AWS* — `LocalGateway` with the
  **real** gateway-guard interceptor and the component doubles: the
  transformed component request headers (user `Authorization`, correlation
  id, `Idempotency-Key` only for the side-effecting tool), success
  passthrough, the normalised tool error for component 400/403/404/409/503/
  504 (component + category only; no internal detail), the validation refusal
  naming the invalid field and an unknown tool name refused with zero
  component requests;
* *(d) notifications tool surface* — `list_my_notifications` through the
  delivered `notifications_wsgi.py` harness as `pm-1`: only `pm-1`'s rows,
  newest first, no state change; an undeclared recipient/user filter is
  rejected by the closed input schema and, when forced past the schema, the
  API still returns only the caller's rows; `pm-2`'s `n-2` never appears; the
  empty state returns `[]`;
* *(e) project-management manifest scenario (harness only)* — the delivered
  23-tool manifest loads as allowlist configuration through the generator
  (`--manifest`), no third gateway target is registered, and the
  `getProjectSite` refusal for a customer-b site as `pm-1` (customer-a) is
  asserted through the real project-management handler's authorization path
  with an injected deny decision.

The delivered harnesses (`tests/contract/*_wsgi.py`) are imported read-only.
Run (from the repository root)::

    uv run --with schemathesis pytest tests/contract/test_agent_runtime_and_mcp_gateway.py -q
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping, Sequence

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CONTRACTS = ROOT / "contracts" / "openapi"
GENERATOR = ROOT / "infra" / "lib" / "agent-runtime" / "generate-target-specs.ts"
ALLOWLISTS_SOURCE = ROOT / "infra" / "lib" / "agent-runtime" / "allowlists.ts"
AGENT_RUNTIME_MODULES = ROOT / "infra" / "lib" / "agent-runtime"
TSX = ROOT / "node_modules" / ".bin" / "tsx"
PM_MANIFEST = ROOT / "services" / "project-management" / "mcp" / "tool-manifest.json"

# The contract harnesses are imported read-only (each installs its fakes and
# the caller injection at import; the tests re-apply the matching caller
# injection around every call).
sys.path.insert(0, str(ROOT / "tests" / "contract"))

import model_registry_wsgi  # noqa: E402,F401  (imported read-only; 7.2 drives it)
import notifications_wsgi  # noqa: E402
import product_catalog_wsgi  # noqa: E402
import project_management_wsgi  # noqa: E402
from galaxy_common.auth import Caller  # noqa: E402

from galaxy_sample_agent import auth  # noqa: E402
from galaxy_sample_agent.evals.doubles import (  # noqa: E402
    LocalGateway,
    FakeNotifications,
    FakeProductCatalog,
    FakeTokenEndpoint,
)
from galaxy_sample_agent.evals.fake_components import (  # noqa: E402
    ComponentResponse,
    tmf_error,
)
from galaxy_sample_agent.gateway_guard.config import (  # noqa: E402
    SIDE_EFFECTING_TOOLS,
    GuardConfig,
)
from galaxy_sample_agent.runtime.gateway_client import ToolError  # noqa: E402
from galaxy_sample_agent.runtime.tool_descriptors import (  # noqa: E402
    TOOL_DESCRIPTORS,
)

#: The product-catalog and notifications contracts (loaded for description and
#: parameter assertions).
PRODUCT_CATALOG_CONTRACT: Mapping[str, Any] = yaml.safe_load(
    (CONTRACTS / "product-catalog.yaml").read_text(encoding="utf-8")
)
NOTIFICATIONS_CONTRACT: Mapping[str, Any] = yaml.safe_load(
    (CONTRACTS / "notifications.yaml").read_text(encoding="utf-8")
)

#: The exact four gateway tools across the two targets (design › Agents and MCP).
EXPECTED_TOOLS_BY_TARGET: Mapping[str, tuple[str, ...]] = {
    "product-catalog": (
        "listProductSpecification",
        "getProductSpecification",
        "updateProductSpecification",
    ),
    "notifications": ("list_my_notifications",),
}

#: Unlisted contract operations that must never appear in the generated docs.
UNLISTED_OPERATIONS = (
    "deleteProductSpecification",
    "approvePromotionRequest",
    "listReferenceData",
    "markNotificationRead",
    "triggerDeadlineSweep",
    "listNotificationRule",
)

#: The forbidden plain-schema keywords (AgentCore's supported OpenAPI subset).
FORBIDDEN_SCHEMA_KEYWORDS = ("oneOf", "anyOf", "allOf", "$ref")

#: Gateway tool name the PM manifest harness configures (no third target is
#: registered in this change).
PM_SITE_TOOL = "getProjectSite"

#: The fixed customer-b site id the PM harness refusal test seeds (`site-b`
#: under the customer-b project; `pm-1` is assigned only to customer-a `c-1`).
PM_SITE_B_ID = uuid.UUID("a1000000-0000-4000-8000-0000000000bb")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _run_generator(
    args: Sequence[str], *, cwd: Path = ROOT, generator: Path = GENERATOR
) -> subprocess.CompletedProcess[str]:
    """Run the generator CLI through tsx as a subprocess.

    ``NODE_PATH`` points at the repository's node_modules so a copied generator
    under ``tmp_path`` (the allowlist-change and missing-operation fixtures)
    resolves its ``yaml`` import while the contract path stays relative to the
    working directory.
    """
    environment = dict(os.environ)
    environment["NODE_PATH"] = str(ROOT / "node_modules")
    return subprocess.run(
        [str(TSX), str(generator), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        env=environment,
    )


def _generated_json(
    args: Sequence[str], *, cwd: Path = ROOT, generator: Path = GENERATOR
) -> dict[str, Any]:
    completed = _run_generator(args, cwd=cwd, generator=generator)
    assert completed.returncode == 0, completed.stderr
    payload: Any = json.loads(completed.stdout)
    assert isinstance(payload, dict)
    return payload


def _walk_keys(value: Any) -> Iterator[tuple[str, Any]]:
    """Yield every ``(key, value)`` pair anywhere inside a JSON value."""
    if isinstance(value, Mapping):
        for key, item in value.items():
            yield str(key), item
            yield from _walk_keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_keys(item)


def _assert_no_unsupported_schema_keywords(value: Any) -> None:
    """Assert no oneOf/anyOf/allOf/$ref nor an open additionalProperties."""
    for key, item in _walk_keys(value):
        assert key not in FORBIDDEN_SCHEMA_KEYWORDS, f"emitted document carries {key}"
        assert not (key == "additionalProperties" and item is True), (
            "emitted document carries an open additionalProperties: true"
        )


def _tool_by_name(target: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    for tool in target["tools"]:
        if tool["toolName"] == name:
            return tool
    raise AssertionError(f"tool {name!r} is missing from target {target['targetName']}")


def _target_by_name(payload: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    for target in payload["targets"]:
        if target["targetName"] == name:
            return target
    raise AssertionError(f"target {name!r} is missing from the generator output")


def _pressure_param_names(contract: Mapping[str, Any], path: str, method: str) -> set[str]:
    """Non-header parameter names of one contract operation (refs resolved)."""
    operation = contract["paths"][path][method]
    names: set[str] = set()
    for parameter in operation.get("parameters", []):
        resolved = _resolve_ref(contract, parameter)
        if resolved.get("in") != "header":
            names.add(str(resolved["name"]))
    return names


def _resolve_ref(contract: Mapping[str, Any], value: Mapping[str, Any]) -> Mapping[str, Any]:
    """Resolve one local ``$ref`` (one level; the contracts use direct refs)."""
    ref = value.get("$ref")
    if not isinstance(ref, str):
        return value
    node: Any = contract
    for part in ref.lstrip("#/").split("/"):
        node = node[part]
    return node


def _schema_accepts(schema: Mapping[str, Any], payload: Mapping[str, Any]) -> bool:
    """Whether a closed JSON-Schema object accepts ``payload``.

    Only the closure rule this harness needs: with ``additionalProperties:
    False`` every payload key must be a declared property.
    """
    properties = set(schema.get("properties", {}))
    if schema.get("additionalProperties") is False:
        return set(payload).issubset(properties)
    return True


@contextmanager
def _product_catalog_caller() -> Iterator[None]:
    """Keep the product-catalog caller injection active for the wrapped block.

    `product_catalog_wsgi` does not ship a `caller_injection()` context
    manager (it relies on import-time injection); this re-applies its injection
    and restores the previous `authenticate` afterwards (the m-0200 lesson).
    """
    handler_module = sys.modules["galaxy_common.handler"]
    previous = handler_module.authenticate
    product_catalog_wsgi._inject_caller()  # type: ignore[attr-defined]
    try:
        yield
    finally:
        handler_module.authenticate = previous  # type: ignore[attr-defined]


@contextmanager
def _gateway_stack():
    """A loopback gateway with the real guard and the component doubles."""
    token_endpoint = FakeTokenEndpoint()
    catalog = FakeProductCatalog()
    notifications = FakeNotifications()
    gateway = LocalGateway(
        guard_config=GuardConfig(auth=token_endpoint.web_auth_config()),
        runtime_client_id=token_endpoint.runtime_client_id,
        catalog=catalog,
        notifications=notifications,
        timeout_delay_s=0.05,
    )
    client = gateway.make_client(token_provider=token_endpoint.mint_client_token)
    try:
        yield SimpleNamespace(
            token_endpoint=token_endpoint,
            gateway=gateway,
            client=client,
            catalog=catalog,
            notifications=notifications,
        )
    finally:
        gateway.close()
        token_endpoint.close()
        auth.reset_jwks_resolvers()


def _user_token(stack: Any, sub: str = "u-2", roles: Sequence[str] = ("catalogManager",)) -> str:
    return stack.token_endpoint.mint_user_token(sub, roles=roles)


def _notification_row(
    notification_id: uuid.UUID,
    *,
    recipient: str,
    state: str,
    created_at: datetime,
    source_event_id: str,
    category: str,
    title: str,
    body: str,
    order_id: str,
) -> dict[str, Any]:
    """One notification row for the notifications harness's fake DSQL."""
    return {
        "id": str(notification_id),
        "recipient_user_id": recipient,
        "channel": "in-app",
        "category": category,
        "severity": "warning",
        "title": title,
        "body": body,
        "rule_id": str(notifications_wsgi.RULE_ID),
        "rule_name": "jeopardy-project-pm",
        "order_id": order_id,
        "project_id": None,
        "task_id": None,
        "task_title": None,
        "task_due_date": None,
        "source_event_id": source_event_id,
        "correlation_id": "corr-seed",
        "recipient_email": None,
        "state": state,
        "delivery_state": None,
        "delivery_last_error": None,
        "delivery_updated_at": None,
        "created_at": created_at,
        "read_at": None,
        "updated_at": created_at,
    }


#: The pm-1/pm-2 notification rows seeded into the notifications harness for
#: the `list_my_notifications` tool-surface tests (pm-1 two unread + one read,
#: pm-2 one unread `n-2`).
PM1_UNREAD_1 = uuid.UUID("e2000000-0000-4000-8000-000000000001")
PM1_UNREAD_2 = uuid.UUID("e2000000-0000-4000-8000-000000000002")
PM1_READ = uuid.UUID("e2000000-0000-4000-8000-000000000003")
PM2_N2 = uuid.UUID("e2000000-0000-4000-8000-000000000004")


def _seed_notification_rows() -> list[dict[str, Any]]:
    return [
        _notification_row(
            PM1_UNREAD_1,
            recipient="pm-1",
            state="unread",
            created_at=datetime(2026, 12, 14, 11, 30, tzinfo=UTC),
            source_event_id="ev-nt-pm1-a",
            category="at-risk",
            title="Product specification ps-1 is at risk",
            body="Product specification ps-1 needs attention.",
            order_id="po-1",
        ),
        _notification_row(
            PM1_UNREAD_2,
            recipient="pm-1",
            state="unread",
            created_at=datetime(2026, 12, 14, 10, 30, tzinfo=UTC),
            source_event_id="ev-nt-pm1-b",
            category="jeopardy",
            title="Jeopardy on order po-2",
            body="A plan item of order po-2 is in jeopardy.",
            order_id="po-2",
        ),
        _notification_row(
            PM1_READ,
            recipient="pm-1",
            state="read",
            created_at=datetime(2026, 12, 14, 9, 0, tzinfo=UTC),
            source_event_id="ev-nt-pm1-c",
            category="milestone-reached",
            title="Milestone reached on order po-3",
            body="The installation milestone of order po-3 was reached.",
            order_id="po-3",
        ),
        _notification_row(
            PM2_N2,
            recipient="pm-2",
            state="unread",
            created_at=datetime(2026, 12, 14, 11, 0, tzinfo=UTC),
            source_event_id="ev-nt-pm2-a",
            category="po-sent",
            title="Product order po-9 sent",
            body="Product order po-9 was sent to fulfillment.",
            order_id="po-9",
        ),
    ]


def _seed_notifications() -> Any:
    """Reset the notifications harness and seed the pm-1/pm-2 rows."""
    notifications_wsgi.reset_harness()
    conn = notifications_wsgi.dsql()
    conn.seed("notification", _seed_notification_rows())
    return conn


def _pm1_caller() -> Caller:
    return Caller(kind="user", subject="pm-1", roles=("customerProjectManager",))


# ---------------------------------------------------------------------------
# (a) Generated target schema
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def generated_target_documents(tmp_path_factory: pytest.TempPathFactory) -> Any:
    """Run the generator once for the whole module (custom endpoint argument)."""
    out_dir = tmp_path_factory.mktemp("generated-target-specs")
    servers_url_template = "https://api.galaxy.test/{component}"
    payload = _generated_json(
        [
            "--out",
            str(out_dir),
            "--servers-url",
            servers_url_template,
            "--json",
        ]
    )
    return SimpleNamespace(payload=payload, out_dir=out_dir)


def test_ai_agents__gateway_target_exposes_configured_tool_allowlist__exactly_four_tools_two_targets(
    generated_target_documents: Any,
) -> None:
    """Spec: Catalog target exposes exactly its allowlisted operations +
    Notifications target exposes exactly one read-only tool.

    The generator emits two targets and exactly the four allowlisted tools:
    three product-catalog tools and the single `list_my_notifications` tool.
    Every emitted operationId equals its tool name; unlisted operations are
    absent; no oneOf/anyOf/allOf/$ref remains; the inline payload fits the
    32,768-byte limit.
    """
    payload = generated_target_documents.payload
    targets = payload["targets"]
    assert [target["targetName"] for target in targets] == [
        "product-catalog",
        "notifications",
    ]
    for target in targets:
        expected = EXPECTED_TOOLS_BY_TARGET[target["targetName"]]
        assert tuple(tool["toolName"] for tool in target["tools"]) == expected
        assert tuple(tool["operationId"] for tool in target["tools"]) == expected
        assert all(
            tool["operationId"] == tool["toolName"] for tool in target["tools"]
        )
        assert target["inlinePayloadBytes"] <= target["inlinePayloadLimitBytes"] == 32768
        assert target["inlinePayloadBytes"] == len(target["inlinePayload"].encode("utf-8"))

        document = target["document"]
        assert document["openapi"] == "3.1.0"
        assert document["info"]["title"] == (
            f"Galaxy gateway target: {target['targetName']}"
        )
        assert document["servers"] == [
            {"url": f"https://api.galaxy.test/{target['targetName']}"}
        ]
        _assert_no_unsupported_schema_keywords(document)

        emitted_operations = [
            operation["operationId"]
            for path_item in document["paths"].values()
            for operation in path_item.values()
            if isinstance(operation, Mapping) and "operationId" in operation
        ]
        assert sorted(emitted_operations) == sorted(expected)
        rendered = json.dumps(document)
        for unlisted in UNLISTED_OPERATIONS:
            assert unlisted not in rendered

    # Both generated files exist on disk with the documented names.
    for name in ("product-catalog", "notifications"):
        generated_file = generated_target_documents.out_dir / f"{name}.openapi.json"
        assert generated_file.is_file()
        assert json.loads(generated_file.read_text(encoding="utf-8")) == _target_by_name(
            payload, name
        )["document"]


def test_ai_agents__gateway_target_exposes_configured_tool_allowlist__descriptions_and_input_schemas_come_from_the_contract(
    generated_target_documents: Any,
) -> None:
    """Spec: each exposed tool carries a description written for an agent from
    the operation's contract summary and description and an input schema
    matching the operation's parameters/body."""
    payload = generated_target_documents.payload
    catalog = _target_by_name(payload, "product-catalog")
    notifications = _target_by_name(payload, "notifications")

    list_tool = _tool_by_name(catalog, "listProductSpecification")
    assert list_tool["description"].startswith("List product specifications")
    assert "Returns a paginated list of product specification versions" in list_tool[
        "description"
    ]
    assert set(list_tool["inputSchema"]["properties"]) == {
        "offset",
        "limit",
        "fields",
        "lifecycleStatus",
        "name",
        "environment",
        "archetype",
    }
    assert "X-Correlation-Id" not in list_tool["inputSchema"]["properties"]
    assert list_tool["inputSchema"]["properties"]["lifecycleStatus"]["enum"] == [
        "draft",
        "test",
        "active",
        "retired",
    ]
    assert list_tool["inputSchema"]["properties"]["limit"]["minimum"] == 1
    assert list_tool["inputSchema"]["properties"]["limit"]["maximum"] == 1000

    get_tool = _tool_by_name(catalog, "getProductSpecification")
    assert get_tool["description"].startswith("Read one product specification version")
    assert "Returns the product specification version with the given id" in get_tool[
        "description"
    ]
    assert set(get_tool["inputSchema"]["properties"]) == {"fields", "id"}
    assert get_tool["inputSchema"]["required"] == ["id"]

    update_tool = _tool_by_name(catalog, "updateProductSpecification")
    assert update_tool["description"].startswith(
        "Merge-patch a specification — content edits and lifecycle transitions"
    )
    assert "Updates the specification with `application/merge-patch+json`" in update_tool[
        "description"
    ]
    update_properties = set(update_tool["inputSchema"]["properties"])
    contract_update = PRODUCT_CATALOG_CONTRACT["components"]["schemas"][
        "ProductSpecificationUpdate"
    ]
    assert update_properties == {"id"} | set(contract_update["properties"])
    assert update_tool["inputSchema"]["required"] == ["id"]
    assert update_tool["inputSchema"]["additionalProperties"] is False
    assert update_tool["inputSchema"]["properties"]["lifecycleStatus"]["enum"] == [
        "draft",
        "test",
        "active",
        "retired",
    ]
    assert update_tool["inputSchema"]["properties"]["id"]["minLength"] == 1
    # Only path/query inputs and the application/json body: no header inputs.
    assert "X-Correlation-Id" not in update_properties
    assert "Idempotency-Key" not in update_properties

    notifications_tool = _tool_by_name(notifications, "list_my_notifications")
    assert notifications_tool["description"].startswith(
        "List the calling user's notifications"
    )
    assert "authenticated caller's own" in notifications_tool["description"]
    notifications_schema = notifications_tool["inputSchema"]
    assert set(notifications_schema["properties"]) == {
        "unread",
        "category",
        "orderId",
        "offset",
        "limit",
    }
    assert notifications_schema["additionalProperties"] is False
    assert notifications_schema["properties"]["unread"]["type"] == "boolean"
    assert notifications_schema["properties"]["category"]["enum"] == [
        "jeopardy",
        "milestone-reached",
        "po-sent",
        "task-due",
        "overdue",
        "at-risk",
    ]

    # The descriptions carry the contract text verbatim (not invented).
    assert "List product specifications" in PRODUCT_CATALOG_CONTRACT["paths"][
        "/productSpecification"
    ]["get"]["summary"]
    assert "List the calling user's notifications" in NOTIFICATIONS_CONTRACT["paths"][
        "/notification"
    ]["get"]["summary"]


def test_ai_agents__notifications_target_exposes_exactly_one_read_only_tool__read_only_with_no_confirmation(
    generated_target_documents: Any,
) -> None:
    """Spec: the one notifications tool is read-only with no confirmation turn,
    and no rule/mark-as-read/resend/unread-count/sweep tool exists."""
    notifications = _target_by_name(generated_target_documents.payload, "notifications")
    assert tuple(tool["toolName"] for tool in notifications["tools"]) == (
        "list_my_notifications",
    )
    descriptor = TOOL_DESCRIPTORS["list_my_notifications"]
    assert descriptor.side_effecting is False
    assert descriptor.permission is None
    assert SIDE_EFFECTING_TOOLS == frozenset({"updateProductSpecification"})
    guard_config = GuardConfig(
        auth=auth.AuthConfig(
            issuer="https://issuer.test",
            audience=("web-client",),
            jwks_url="https://issuer.test/.well-known/jwks.json",
        )
    )
    assert guard_config.knows_tool("list_my_notifications") is True
    assert guard_config.is_side_effecting("list_my_notifications") is False

    rendered = json.dumps(notifications["document"])
    for forbidden_operation in (
        "markNotificationRead",
        "resendNotificationDelivery",
        "retrieveNotificationUnreadCount",
        "triggerDeadlineSweep",
        "listNotificationRule",
        "createNotificationRule",
        "updateNotificationRule",
        "retrieveNotificationRule",
        "listNotificationDelivery",
        "listNotificationUnresolvedResolution",
        "retrieveNotification",
    ):
        assert forbidden_operation not in rendered
    # Exactly one path and one operation in the notifications target document.
    assert list(notifications["document"]["paths"]) == ["/notification"]
    assert list(notifications["document"]["paths"]["/notification"]) == ["get"]


def test_ai_agents__allowlist_change_adds_a_tool_without_component_or_agent_code_change(
    tmp_path: Path,
) -> None:
    """Spec: Allowlist change adds a tool without a component or agent code
    change — adding `listReferenceData` to the allowlist configuration emits a
    fourth catalog tool against the real contract with the same code path."""
    original_allowlists = ALLOWLISTS_SOURCE.read_text(encoding="utf-8")
    copied_modules = tmp_path / "agent-runtime"
    shutil.copytree(AGENT_RUNTIME_MODULES, copied_modules)
    allowlists_copy = copied_modules / "allowlists.ts"
    source = allowlists_copy.read_text(encoding="utf-8")
    target_entry = "{ operationId: 'updateProductSpecification' },"
    assert target_entry in source
    edited = source.replace(
        target_entry,
        target_entry + "\n      { operationId: 'listReferenceData' },",
    )
    assert edited != source
    allowlists_copy.write_text(edited, encoding="utf-8")

    payload = _generated_json(
        ["--json"], generator=copied_modules / "generate-target-specs.ts"
    )
    catalog = _target_by_name(payload, "product-catalog")
    names = tuple(tool["toolName"] for tool in catalog["tools"])
    assert len(names) == 4
    assert set(names) == set(EXPECTED_TOOLS_BY_TARGET["product-catalog"]) | {
        "listReferenceData"
    }
    added_tool = _tool_by_name(catalog, "listReferenceData")
    assert added_tool["operationId"] == "listReferenceData"
    assert added_tool["description"].startswith("List reference data entries")
    assert set(added_tool["inputSchema"]["properties"]) == {
        "offset",
        "limit",
        "fields",
        "type",
        "status",
    }
    # The repository allowlist source itself was never edited (configuration
    # change only; no component or agent code changed).
    assert ALLOWLISTS_SOURCE.read_text(encoding="utf-8") == original_allowlists


def test_ai_agents__gateway_target_exposes_configured_tool_allowlist__contract_change_changes_the_emitted_schema(
    tmp_path: Path,
) -> None:
    """Design › Generated target OpenAPI rules: a changed contract description
    or parameter regenerates the tool schema (drift is caught by the emitted
    schema, not by component/agent code)."""
    contracts_dir = tmp_path / "contracts" / "openapi"
    contracts_dir.mkdir(parents=True)
    for name in ("product-catalog.yaml", "notifications.yaml"):
        shutil.copy(CONTRACTS / name, contracts_dir / name)

    mutated_path = contracts_dir / "product-catalog.yaml"
    contract = yaml.safe_load(mutated_path.read_text(encoding="utf-8"))
    contract["paths"]["/productSpecification"]["get"]["description"] = (
        "MUTATED DESCRIPTION: drifted contract text for the drift test."
    )
    contract["components"]["parameters"]["Limit"]["schema"]["maximum"] = 999
    mutated_path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")

    payload = _generated_json(["--json"], cwd=tmp_path)
    catalog = _target_by_name(payload, "product-catalog")
    list_tool = _tool_by_name(catalog, "listProductSpecification")
    assert "MUTATED DESCRIPTION: drifted contract text for the drift test." in list_tool[
        "description"
    ]
    assert list_tool["inputSchema"]["properties"]["limit"]["maximum"] == 999


def test_ai_agents__gateway_target_exposes_configured_tool_allowlist__missing_operation_fails_synthesis(
    tmp_path: Path,
) -> None:
    """Design › Generated target OpenAPI rules: an allowlisted operation
    missing from the contract throws at synthesis, naming the entry, the
    contract path and the reason (it never silently produces a document)."""
    copied_modules = tmp_path / "agent-runtime"
    shutil.copytree(AGENT_RUNTIME_MODULES, copied_modules)
    allowlists_copy = copied_modules / "allowlists.ts"
    source = allowlists_copy.read_text(encoding="utf-8")
    entry = "{ operationId: 'listProductSpecification' },"
    assert entry in source
    allowlists_copy.write_text(
        source.replace(entry, "{ operationId: 'listProductSpecifications' },"),
        encoding="utf-8",
    )

    completed = _run_generator(
        ["--json"], generator=copied_modules / "generate-target-specs.ts"
    )
    assert completed.returncode == 1
    assert completed.stdout == ""
    stderr = completed.stderr
    assert "listProductSpecifications" in stderr
    assert "contracts/openapi/product-catalog.yaml" in stderr
    assert "not present in the contract" in stderr


# ---------------------------------------------------------------------------
# (c) Gateway/component round trip without AWS
# ---------------------------------------------------------------------------


def test_ai_agents__tool_calls_carry_runtime_authentication_and_acting_user_token__component_request_carries_user_token_correlation_and_idempotency_only_for_side_effecting(
) -> None:
    """Spec: The component request carries the calling user's token, not a
    service account; Correlation id propagates from the agent request to the
    component; the side-effecting call carries Idempotency-Key, reads never do.

    Drives every gateway tool's MCP `tools/call` through the **real** guard
    handler and the component double.
    """
    with _gateway_stack() as stack:
        user_token = _user_token(stack, "pm-1", ("catalogManager",))
        m2m_token = stack.token_endpoint.mint_client_token()
        correlation = "corr-contract-123"

        read_result = stack.client.call_tool(
            "listProductSpecification",
            {"lifecycleStatus": "active"},
            caller_token=user_token,
            correlation_id=correlation,
            component="product-catalog",
        )
        assert read_result.tool == "listProductSpecification"
        parsed = json.loads(read_result.text)
        assert [item["id"] for item in parsed] == ["ps-2"]
        read_request = stack.catalog.requests[-1]
        assert read_request.tool == "listProductSpecification"
        assert read_request.method == "GET"
        assert read_request.path == (
            "/tmf-api/productCatalogManagement/v5/productSpecification"
        )
        assert read_request.headers == {
            "Authorization": f"Bearer {user_token}",
            "X-Correlation-Id": correlation,
        }
        assert "X-Galaxy-Caller-Token" not in read_request.headers
        assert "Idempotency-Key" not in read_request.headers
        assert m2m_token not in json.dumps(dict(read_request.headers))
        assert user_token not in json.dumps(dict(read_request.arguments))
        assert user_token not in json.dumps(read_request.body)

        get_result = stack.client.call_tool(
            "getProductSpecification",
            {"id": "ps-1"},
            caller_token=user_token,
            correlation_id="corr-contract-get",
            component="product-catalog",
        )
        assert json.loads(get_result.text)["id"] == "ps-1"
        get_request = stack.catalog.requests[-1]
        assert get_request.method == "GET"
        assert get_request.path.endswith("/productSpecification/ps-1")
        assert get_request.headers == {
            "Authorization": f"Bearer {user_token}",
            "X-Correlation-Id": "corr-contract-get",
        }

        update_result = stack.client.call_tool(
            "updateProductSpecification",
            {"id": "ps-1", "lifecycleStatus": "active"},
            caller_token=user_token,
            correlation_id="corr-contract-update",
            idempotency_key="idem-contract-1",
            component="product-catalog",
        )
        assert json.loads(update_result.text)["lifecycleStatus"] == "active"
        update_request = stack.catalog.requests[-1]
        assert update_request.method == "PATCH"
        assert update_request.path.endswith("/productSpecification/ps-1")
        assert update_request.headers == {
            "Authorization": f"Bearer {user_token}",
            "X-Correlation-Id": "corr-contract-update",
            "Idempotency-Key": "idem-contract-1",
        }
        assert "X-Galaxy-Caller-Token" not in update_request.headers
        assert m2m_token not in json.dumps(dict(update_request.headers))
        assert stack.catalog.lifecycle_status("ps-1") == "active"
        assert len(stack.catalog.state_transitions) == 1
        assert len(stack.catalog.events) == 1
        assert stack.catalog.events[0]["correlationId"] == "corr-contract-update"

        # The response echoes the correlation id; target headers are dropped.
        assert len(stack.catalog.requests) == 3

        notifications_result = stack.client.call_tool(
            "list_my_notifications",
            {"unread": True},
            caller_token=user_token,
            correlation_id="corr-contract-notifications",
            component="notifications",
        )
        notification_rows = json.loads(notifications_result.text)
        assert {row["id"] for row in notification_rows} == {"n-1", "n-3"}
        assert {row["recipientUserId"] for row in notification_rows} == {"pm-1"}
        notification_request = stack.notifications.requests[-1]
        assert notification_request.method == "GET"
        assert notification_request.path == (
            "/tmf-api/notificationManagement/v1/notification"
        )
        assert notification_request.headers == {
            "Authorization": f"Bearer {user_token}",
            "X-Correlation-Id": "corr-contract-notifications",
        }
        assert "Idempotency-Key" not in notification_request.headers
        assert "X-Galaxy-Caller-Token" not in notification_request.headers


@pytest.mark.parametrize(
    ("status", "category"),
    [
        (400, "validation_error"),
        (403, "authorization_denied"),
        (404, "not_found"),
        (409, "state_conflict"),
        (503, "unavailable"),
        (504, "timeout"),
    ],
)
def test_ai_agents__tool_failures_reported_without_internal_detail__component_error_maps_to_component_and_category(
    status: int, category: str
) -> None:
    """Spec: component unavailable/timed out, validation refusal, authorization
    refusal are reported as `<component>: <category>` with no internal detail.

    The real response interceptor maps the component HTTP status to the fixed
    category vocabulary; the reason/field are carried only where the design
    table allows them.
    """
    with _gateway_stack() as stack:
        user_token = _user_token(stack)
        message = "Invalid value for 'limit': must be an integer between 1 and 1000"
        reason = "InvalidInput"
        if status == 403:
            reason = "Forbidden"
            message = "caller lacks catalogManager"
        elif status == 404:
            reason = "NotFound"
            message = "unknown product specification 'ps-9'"
        elif status == 409:
            reason = "StateConflict"
            message = "transition from 'test' to 'retired' is not allowed"
        elif status in (503, 504):
            reason = "ServiceUnavailable" if status == 503 else "GatewayTimeout"
            message = "the component is unavailable"
        stack.catalog.script(
            "listProductSpecification", tmf_error(status, reason, message)
        )
        with pytest.raises(ToolError) as exc_info:
            stack.client.call_tool(
                "listProductSpecification",
                {"lifecycleStatus": "active"},
                caller_token=user_token,
                correlation_id="corr-error",
                component="product-catalog",
            )
        error = exc_info.value
        assert error.message == f"product-catalog: {category}"
        assert error.component == "product-catalog"
        assert error.category == category
        data = error.data
        assert data["component"] == "product-catalog"
        assert data["category"] == category

        if category == "validation_error":
            assert error.reason == "InvalidInput"
            assert error.field == "limit"
        elif category in ("authorization_denied", "not_found", "state_conflict"):
            assert error.reason == reason
            assert error.field is None
        else:
            assert error.reason is None
            assert error.field is None

        rendered = f"{error.message} {json.dumps(data)}"
        assert "arn:" not in rendered.lower()
        assert "://" not in rendered
        assert "traceback" not in rendered.lower()
        assert "bearer" not in rendered.lower()
        assert len(stack.catalog.requests) == 1


def test_ai_agents__tool_failures_reported_without_internal_detail__hostile_component_error_body_is_dropped(
) -> None:
    """Spec: the gateway MUST NOT expose stack traces, internal addresses,
    credentials or another caller's data — even when the component's own error
    body carries them."""
    with _gateway_stack() as stack:
        user_token = _user_token(stack)
        hostile_reason = "arn:aws:iam::123456789012:role/internal Traceback"
        hostile_message = (
            "https://internal.example/api Bearer secret-token "
            "Invalid value for 'lifecycleStatus': other-caller-data"
        )
        stack.catalog.script(
            "listProductSpecification",
            tmf_error(403, hostile_reason, hostile_message),
        )
        with pytest.raises(ToolError) as exc_info:
            stack.client.call_tool(
                "listProductSpecification",
                {"lifecycleStatus": "active"},
                caller_token=user_token,
                correlation_id="corr-hostile",
                component="product-catalog",
            )
        error = exc_info.value
        assert error.message == "product-catalog: authorization_denied"
        assert error.category == "authorization_denied"
        # The forbidden reason fragment (arn:/traceback) is dropped entirely.
        assert error.reason is None
        assert error.field is None
        rendered = f"{error.message} {json.dumps(error.data)}"
        for sentinel in (
            "arn:",
            "https://",
            "traceback",
            "bearer",
            "secret-token",
            "other-caller-data",
            "internal.example",
        ):
            assert sentinel not in rendered.lower()


def test_ai_agents__component_rejects_invalid_input_with_a_reason__names_limit_and_lifecycle_status(
) -> None:
    """Spec: Component rejects invalid input with a reason — the tool returns
    the validation refusal naming the invalid field and the catalog stays
    unchanged."""
    with _gateway_stack() as stack:
        user_token = _user_token(stack)
        before = stack.catalog.snapshot()

        with pytest.raises(ToolError) as limit_error:
            stack.client.call_tool(
                "listProductSpecification",
                {"limit": 0},
                caller_token=user_token,
                correlation_id="corr-bad-limit",
                component="product-catalog",
            )
        assert limit_error.value.message == "product-catalog: validation_error"
        assert limit_error.value.field == "limit"
        assert limit_error.value.reason == "InvalidInput"

        with pytest.raises(ToolError) as status_error:
            stack.client.call_tool(
                "listProductSpecification",
                {"lifecycleStatus": "obsolete"},
                caller_token=user_token,
                correlation_id="corr-bad-status",
                component="product-catalog",
            )
        assert status_error.value.message == "product-catalog: validation_error"
        assert status_error.value.field == "lifecycleStatus"

        assert stack.catalog.snapshot() == before


def test_ai_agents__tool_failures_reported_without_internal_detail__component_authorization_refusal_is_surfaced_as_a_refusal(
) -> None:
    """Spec: Component authorization refusal is surfaced as a refusal — the
    tool returns a refusal naming the reason and the component, no data from
    the refusal is disclosed beyond the reason, and the call is not retried."""
    with _gateway_stack() as stack:
        user_token = _user_token(stack)
        stack.catalog.script(
            "updateProductSpecification",
            tmf_error(
                403,
                "Forbidden",
                "other caller's data: ps-secret other-caller-row",
            ),
        )
        with pytest.raises(ToolError) as exc_info:
            stack.client.call_tool(
                "updateProductSpecification",
                {"id": "ps-1", "lifecycleStatus": "active"},
                caller_token=user_token,
                correlation_id="corr-authz",
                idempotency_key="idem-authz-1",
                component="product-catalog",
            )
        error = exc_info.value
        assert error.message == "product-catalog: authorization_denied"
        assert error.reason == "Forbidden"
        assert error.field is None
        assert "other-caller-row" not in json.dumps(error.data)
        assert "ps-secret" not in json.dumps(error.data)
        assert len(stack.catalog.requests) == 1, "the refusal is not retried"
        assert stack.catalog.lifecycle_status("ps-1") == "test"
        assert stack.catalog.state_transitions == []


def test_ai_agents__gateway_target_exposes_configured_tool_allowlist__unknown_tool_name_is_refused_with_zero_component_requests(
) -> None:
    """Spec: Unknown tool name is refused — the call fails with an error naming
    the unknown tool and no component API request is made."""
    with _gateway_stack() as stack:
        user_token = _user_token(stack)
        m2m_token = stack.token_endpoint.mint_client_token()
        correlation = "corr-unknown-tool"
        raw_body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "deleteProductSpecification",
                    "arguments": {"id": "ps-1"},
                },
            }
        ).encode("utf-8")
        response = stack.gateway.transport(
            "POST",
            stack.gateway.url,
            {
                "Authorization": f"Bearer {m2m_token}",
                "X-Galaxy-Caller-Token": user_token,
                "X-Correlation-Id": correlation,
                "Content-Type": "application/json",
            },
            raw_body,
            10.0,
        )
        assert response.status == 404
        payload = json.loads(response.body)
        assert payload["error"]["data"]["category"] == "unknown_tool"
        assert "deleteProductSpecification" in payload["error"]["message"]
        assert "unknown tool" in payload["error"]["message"].lower()
        assert stack.catalog.requests == []
        assert stack.notifications.requests == []

        with pytest.raises(ToolError) as exc_info:
            stack.client.call_tool(
                "deleteProductSpecification",
                {"id": "ps-1"},
                caller_token=user_token,
                correlation_id=correlation,
                component="gateway",
            )
        error = exc_info.value
        assert error.category == "unknown_tool"
        assert error.tool == "deleteProductSpecification"
        assert error.message == "gateway: unknown_tool"
        assert stack.catalog.requests == []
        assert stack.notifications.requests == []


# ---------------------------------------------------------------------------
# (d) Notifications tool surface through the delivered WSGI harness
# ---------------------------------------------------------------------------


def test_ai_agents__notifications_target_exposes_exactly_one_read_only_tool__agent_lists_the_calling_users_notifications(
) -> None:
    """Spec: Agent lists the calling user's notifications — only `pm-1`'s
    unread notifications returned, newest first, no notification's read state
    or any other state changes."""
    conn = _seed_notifications()
    before = copy.deepcopy(conn.tables["notification"])
    notifications_wsgi.set_caller(_pm1_caller())
    with notifications_wsgi.caller_injection():
        result = notifications_wsgi.call(
            "GET",
            "/tmf-api/notificationManagement/v1/notification?unread=true",
            headers={"X-Correlation-Id": "corr-contract-notifications"},
        )
    assert result.status == 200, result.body
    assert result.headers.get("x-total-count") == "2"
    assert [row["id"] for row in result.body] == [str(PM1_UNREAD_1), str(PM1_UNREAD_2)]
    assert [row["createdDate"] for row in result.body] == sorted(
        [row["createdDate"] for row in result.body], reverse=True
    )
    assert {row["recipientUserId"] for row in result.body} == {"pm-1"}
    assert {row["state"] for row in result.body} == {"unread"}
    assert all(row["channel"] == "in-app" for row in result.body)
    # No state changed (read state, readDate, updatedAt all unchanged).
    assert conn.tables["notification"] == before


def test_ai_agents__notifications_target_exposes_exactly_one_read_only_tool__cannot_reach_another_users_data(
    generated_target_documents: Any,
) -> None:
    """Spec: Notification tool cannot reach another user's data — a filter
    naming `pm-2` is rejected by the closed input schema, and when forced past
    it the API still returns only `pm-1`'s rows; `pm-2`'s `n-2` never appears."""
    notifications = _target_by_name(generated_target_documents.payload, "notifications")
    schema = _tool_by_name(notifications, "list_my_notifications")["inputSchema"]
    assert schema["additionalProperties"] is False
    assert "recipientUserId" not in schema["properties"]
    assert "user" not in schema["properties"]
    assert _schema_accepts(schema, {"unread": True}) is True
    assert _schema_accepts(schema, {"recipientUserId": "pm-2"}) is False
    assert _schema_accepts(schema, {"user": "pm-2"}) is False
    assert _schema_accepts(schema, {"unread": True, "recipientUserId": "pm-2"}) is False

    conn = _seed_notifications()
    before = copy.deepcopy(conn.tables["notification"])
    notifications_wsgi.set_caller(_pm1_caller())
    with notifications_wsgi.caller_injection():
        result = notifications_wsgi.call(
            "GET",
            "/tmf-api/notificationManagement/v1/notification"
            "?recipientUserId=pm-2&user=pm-2&limit=50",
            headers={"X-Correlation-Id": "corr-contract-notifications-forced"},
        )
    assert result.status == 200, result.body
    ids = [row["id"] for row in result.body]
    assert str(PM2_N2) not in ids
    assert "n-2" not in json.dumps([row["id"] for row in result.body])
    assert {row["recipientUserId"] for row in result.body} == {"pm-1"}
    assert set(ids) == {str(PM1_UNREAD_1), str(PM1_UNREAD_2), str(PM1_READ)}
    assert conn.tables["notification"] == before


def test_ai_agents__notifications_target_exposes_exactly_one_read_only_tool__empty_state_returns_an_empty_list(
) -> None:
    """Design › Test design hooks: the empty-state user `pm-empty` receives an
    empty list (no foreign rows, no error)."""
    conn = _seed_notifications()
    before = copy.deepcopy(conn.tables["notification"])
    notifications_wsgi.set_caller(Caller(kind="user", subject="pm-empty", roles=()))
    with notifications_wsgi.caller_injection():
        result = notifications_wsgi.call(
            "GET",
            "/tmf-api/notificationManagement/v1/notification",
            headers={"X-Correlation-Id": "corr-contract-notifications-empty"},
        )
    assert result.status == 200
    assert result.body == []
    assert result.headers.get("x-total-count") == "0"
    assert conn.tables["notification"] == before


# ---------------------------------------------------------------------------
# (e) Project-management manifest scenario (harness only, no third target)
# ---------------------------------------------------------------------------


def test_ai_agents__component_authorization_applies_to_the_acting_user__project_management_manifest_loads_as_harness_allowlist_only_with_two_targets(
    tmp_path: Path,
) -> None:
    """Spec: A user sees only their assigned customers' project sites through a
    tool — the delivered 23-tool manifest loads as allowlist configuration
    through the generator CLI, and no third gateway target is registered (the
    default allowlist carries only product-catalog and notifications)."""
    payload = _generated_json(
        [
            "--manifest",
            str(PM_MANIFEST),
            "--json",
        ]
    )
    assert len(payload["targets"]) == 1
    target = payload["targets"][0]
    assert target["targetName"] == "project-management"
    assert len(target["tools"]) == 23
    manifest = json.loads(PM_MANIFEST.read_text(encoding="utf-8"))
    assert len(manifest["tools"]) == 23
    by_name = {tool["toolName"]: tool for tool in target["tools"]}
    for manifest_tool in manifest["tools"]:
        generated_tool = by_name[manifest_tool["name"]]
        assert generated_tool["operationId"] == manifest_tool["name"]
        assert generated_tool["sourceOperationId"] == manifest_tool["backingOperation"]
        if "sideEffecting" in manifest_tool:
            assert generated_tool["sideEffecting"] == manifest_tool["sideEffecting"]
        if "requiresUserConfirmation" in manifest_tool:
            assert generated_tool["requiresUserConfirmation"] == (
                manifest_tool["requiresUserConfirmation"]
            )
    assert "getProjectSite" in by_name
    assert "listProjectSite" in by_name
    assert any(tool.get("sideEffecting") for tool in target["tools"])

    # No third gateway target is registered in this change: the default
    # generator emits exactly the two targets, and the allowlist configuration
    # source never names project-management.
    default_payload = _generated_json(["--json"])
    assert [entry["targetName"] for entry in default_payload["targets"]] == [
        "product-catalog",
        "notifications",
    ]
    allowlists_source = ALLOWLISTS_SOURCE.read_text(encoding="utf-8")
    assert "project-management" not in allowlists_source
    assert "projectManagement" not in allowlists_source


def test_ai_agents__component_authorization_applies_to_the_acting_user__project_site_refused_for_unassigned_customer(
) -> None:
    """Spec: A user sees only their assigned customers' project sites through
    a tool — user `pm-1` (assigned to customer `c-1` only) invoking
    `getProjectSite` for a `site-b` belonging to customer `c-2`'s project is
    refused with a permission error, no site data is returned, and the refusal
    comes from the component's authorization decision for `pm-1`."""
    project_management_wsgi.reset_harness()
    project_management_wsgi.set_caller(project_management_wsgi.PM_CALLER)
    project_management_wsgi.set_policy(decision="EXPLICIT_DENY")
    project_management_wsgi.seed_rows(
        "project_site",
        [
            {
                "id": PM_SITE_B_ID,
                "customer_project_id": project_management_wsgi.PROJ_B_ID,
                "site_code": "site-b",
                "site_name": "Globex Branch",
                "place_ref": {"code": "site-b"},
                "rolled_up_status": "pending",
                "created_at": project_management_wsgi.SEED_TS,
                "updated_at": project_management_wsgi.SEED_TS,
            }
        ],
    )
    with project_management_wsgi.caller_injection():
        result = project_management_wsgi.call(
            "GET",
            f"/tmf-api/projectManagement/v5/projectSite/{PM_SITE_B_ID}",
            headers={"X-Correlation-Id": "corr-contract-pm-site"},
        )
    assert result.status == 403, result.body
    assert isinstance(result.body, dict)
    assert result.body.get("code") == "403"
    assert "site" not in json.dumps(result.body).lower() or (
        "siteName" not in json.dumps(result.body)
        and "siteCode" not in json.dumps(result.body)
    )
    assert "Globex Branch" not in json.dumps(result.body)
    assert "projectSite" not in json.dumps(result.body)

    policy_calls = project_management_wsgi.policy_calls()
    assert policy_calls, "the component's authorization path decided the call"
    decision_call = policy_calls[-1]
    assert decision_call["principal"] == {
        "entityType": "User",
        "entityId": project_management_wsgi.PM_CALLER.subject,
    }
    assert decision_call["action"]["actionId"] == "readProjectData"
    assert decision_call["resource"]["entityType"] == "ProjectRecord"
    assert decision_call["resource"]["entityId"] == str(PM_SITE_B_ID)
    assert decision_call["context"]["targetCustomer"] == {"string": "c-2"}
    assert decision_call["context"]["assignedCustomers"] == {
        "set": [{"string": "c-1"}]
    }


# ---------------------------------------------------------------------------
# Product-catalog contract adapter sanity (read-only harness import)
# ---------------------------------------------------------------------------


def test_ai_agents__gateway_target_exposes_configured_tool_allowlist__generated_catalog_inputs_are_accepted_by_the_real_product_catalog_handler(
) -> None:
    """The generated `listProductSpecification` query inputs (and the
    validation refusal for an invalid one) round-trip through the delivered
    product-catalog handler via its WSGI harness."""
    product_catalog_wsgi.reset_harness()
    with _product_catalog_caller():
        active = product_catalog_wsgi.call(
            "GET",
            "/tmf-api/productCatalogManagement/v5/productSpecification"
            "?lifecycleStatus=active&limit=10&offset=0",
            headers={"X-Correlation-Id": "corr-contract-catalog"},
        )
        assert active.status == 200, active.body
        assert active.headers.get("x-correlation-id") == "corr-contract-catalog"
        assert isinstance(active.body, list)
        assert any(
            item.get("lifecycleStatus") == "active" for item in active.body
        )
        assert all(
            item.get("lifecycleStatus") == "active" for item in active.body
        )

        invalid = product_catalog_wsgi.call(
            "GET",
            "/tmf-api/productCatalogManagement/v5/productSpecification"
            "?limit=0",
            headers={"X-Correlation-Id": "corr-contract-catalog-invalid"},
        )
        assert invalid.status == 400
        assert invalid.body.get("reason") == "InvalidInput"
        assert invalid.headers.get("x-correlation-id") == "corr-contract-catalog-invalid"
