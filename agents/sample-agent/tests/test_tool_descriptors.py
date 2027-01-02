"""Unit tests for ``runtime/tool_descriptors.py`` (task 3.1).

Pins design › Permission descriptor per tool and threat-model T-9: the
descriptor table is the runtime's only tool classification source, its keys
equal the union of both gateway targets' generated tool names (so a new
allowlisted operation without a descriptor fails CI), and the side-effecting
update carries the exact ``PermissionDescriptor`` (Cedar action, resource
type, resource-id argument, environment use, confirmation risk text).
"""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
ALLOWLISTS_TS = REPO_ROOT / "infra" / "lib" / "agent-runtime" / "allowlists.ts"

#: The exact four tools across the two gateway targets (design › MCP and
#: agents: product-catalog three reads/update + notifications list).
EXPECTED_TOOL_NAMES = frozenset(
    {
        "listProductSpecification",
        "getProductSpecification",
        "updateProductSpecification",
        "list_my_notifications",
    }
)

#: Operations that no target exposes and therefore have no descriptor.
UNEXPOSED_TOOL_NAMES = (
    "deleteProductSpecification",
    "approvePromotionRequest",
    "listReferenceData",
    "markNotificationRead",
    "triggerDeadlineSweep",
    "listNotificationRule",
)


def _tool_descriptors() -> Any:
    from galaxy_sample_agent.runtime import tool_descriptors

    return tool_descriptors


def _generated_tool_names() -> set[str]:
    """The union of both targets' tool names from the gateway allowlists.

    Mirrors the generator's rule against
    ``infra/lib/agent-runtime/allowlists.ts`` (``DEFAULT_TARGET_ALLOWLISTS``):
    the exposed tool name is the entry's ``toolName`` override when present,
    else its contract ``operationId``. Parsing the TS source keeps the Python
    unit suite runnable without Node (the CI agent-evals job installs no npm).
    """
    assert ALLOWLISTS_TS.is_file(), f"missing gateway allowlists: {ALLOWLISTS_TS}"
    source = ALLOWLISTS_TS.read_text(encoding="utf-8")
    marker = "DEFAULT_TARGET_ALLOWLISTS"
    assert marker in source, "allowlists.ts must declare DEFAULT_TARGET_ALLOWLISTS"
    block = source[source.index(marker) :]
    names: set[str] = set()
    # Operation entries are flat object literals: match innermost {...} blocks.
    for entry in re.findall(r"\{[^{}]*\}", block):
        tool_name = re.search(r"toolName:\s*'([^']+)'", entry)
        operation_id = re.search(r"operationId:\s*'([^']+)'", entry)
        if tool_name is not None:
            names.add(tool_name.group(1))
        elif operation_id is not None:
            names.add(operation_id.group(1))
    return names


def test_tool_descriptors__descriptor_keys_equal_generated_gateway_tool_set() -> None:
    td = _tool_descriptors()
    generated = _generated_tool_names()
    # Anchors the parser itself: the allowlists currently expose these four.
    assert generated == EXPECTED_TOOL_NAMES
    assert set(td.TOOL_DESCRIPTORS) == generated
    assert len(td.TOOL_DESCRIPTORS) == 4


def test_tool_descriptors__exact_descriptor_table() -> None:
    td = _tool_descriptors()
    permission = td.PermissionDescriptor(
        "manageProductSpecification",
        "ProductSpecification",
        "id",
        True,
        "update product specification {id}: set lifecycleStatus={lifecycleStatus}",
    )
    expected = {
        "listProductSpecification": td.ToolDescriptor(
            "listProductSpecification", "product-catalog", False, None
        ),
        "getProductSpecification": td.ToolDescriptor(
            "getProductSpecification", "product-catalog", False, None
        ),
        "updateProductSpecification": td.ToolDescriptor(
            "updateProductSpecification", "product-catalog", True, permission
        ),
        "list_my_notifications": td.ToolDescriptor(
            "list_my_notifications", "notifications", False, None
        ),
    }
    assert td.TOOL_DESCRIPTORS == expected


def test_tool_descriptors__update_is_the_only_side_effecting_tool() -> None:
    td = _tool_descriptors()
    side_effecting = {
        name
        for name, descriptor in td.TOOL_DESCRIPTORS.items()
        if descriptor.side_effecting
    }
    assert side_effecting == {"updateProductSpecification"}

    update = td.TOOL_DESCRIPTORS["updateProductSpecification"]
    assert update.permission is not None
    assert update.permission.action == "manageProductSpecification"
    assert update.permission.resource_type == "ProductSpecification"
    assert update.permission.resource_id_arg == "id"
    assert update.permission.uses_environment is True
    assert "{id}" in update.permission.risk_text
    assert "{lifecycleStatus}" in update.permission.risk_text


def test_tool_descriptors__read_only_tools_carry_no_permission_descriptor() -> None:
    td = _tool_descriptors()
    for name in (
        "listProductSpecification",
        "getProductSpecification",
        "list_my_notifications",
    ):
        descriptor = td.TOOL_DESCRIPTORS[name]
        assert descriptor.side_effecting is False
        assert descriptor.permission is None

    notifications = td.TOOL_DESCRIPTORS["list_my_notifications"]
    assert notifications.name == "list_my_notifications"
    assert notifications.component == "notifications"


def test_tool_descriptors__descriptor_name_matches_key_and_field_invariants() -> None:
    td = _tool_descriptors()
    for key, descriptor in td.TOOL_DESCRIPTORS.items():
        assert descriptor.name == key
        assert descriptor.component in {"product-catalog", "notifications"}
        if descriptor.side_effecting:
            assert descriptor.permission is not None
            assert descriptor.permission.action
            assert descriptor.permission.resource_type
            assert descriptor.permission.risk_text
        else:
            assert descriptor.permission is None


def test_tool_descriptors__unexposed_operations_have_no_descriptor() -> None:
    td = _tool_descriptors()
    for name in UNEXPOSED_TOOL_NAMES:
        assert name not in td.TOOL_DESCRIPTORS
        assert td.get_tool_descriptor(name) is None


def test_tool_descriptors__get_tool_descriptor_returns_the_table_entry() -> None:
    td = _tool_descriptors()
    for name, descriptor in td.TOOL_DESCRIPTORS.items():
        assert td.get_tool_descriptor(name) is descriptor


def test_tool_descriptors__descriptors_are_frozen() -> None:
    td = _tool_descriptors()
    descriptor = td.TOOL_DESCRIPTORS["updateProductSpecification"]
    assert descriptor.permission is not None
    with pytest.raises(dataclasses.FrozenInstanceError):
        descriptor.side_effecting = False  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        descriptor.permission.action = "readModelRegistry"  # type: ignore[misc]


def test_tool_descriptors__production_module_imports_no_testing_package() -> None:
    source = (
        REPO_ROOT
        / "agents"
        / "sample-agent"
        / "src"
        / "galaxy_sample_agent"
        / "runtime"
        / "tool_descriptors.py"
    ).read_text(encoding="utf-8")
    assert "galaxy_sample_agent.testing" not in source
    assert "import testing" not in source
