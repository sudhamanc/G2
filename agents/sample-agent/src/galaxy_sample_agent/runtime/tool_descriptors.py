"""Per-tool permission descriptors for the sample-agent tool gate (task 3.1).

The table is the runtime's single source of tool classification (design ›
Permission descriptor per tool; threat-model T-9): every tool exposed by the
two gateway targets has exactly one :class:`ToolDescriptor`, and the
descriptor table's keys are pinned by tests to the union of both targets'
generated tool names (``infra/lib/agent-runtime/allowlists.ts``), so a new
allowlisted operation without a descriptor fails CI.

- Read-only tools carry no :class:`PermissionDescriptor` and make no
  permission query and no confirmation turn.
- The side-effecting product-specification update carries the delivered Cedar
  action ``manageProductSpecification`` on ``ProductSpecification:<id>`` and
  attaches ``context.environment`` (the ``has``-guarded
  ``devOnlyAuthoringForbid`` authoring forbid).
- ``list_my_notifications`` is defined here for the tool-surface tests and
  the later project-status agent; the sample agent's own allowlist is the
  three catalog tools.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

__all__ = [
    "TOOL_DESCRIPTORS",
    "PermissionDescriptor",
    "ToolDescriptor",
    "get_tool_descriptor",
]


@dataclass(frozen=True)
class PermissionDescriptor:
    """The Cedar decision inputs for one side-effecting tool.

    ``action`` is the delivered Cedar action id, ``resource_type`` the Cedar
    resource entity type, ``resource_id_arg`` the tool argument carrying the
    resource id (``None`` for collection-level decisions), ``uses_environment``
    whether the evaluation attaches ``context.environment`` (authoring
    actions), and ``risk_text`` the fixed human-readable confirmation text
    template.
    """

    action: str
    resource_type: str
    resource_id_arg: str | None
    uses_environment: bool
    risk_text: str


@dataclass(frozen=True)
class ToolDescriptor:
    """One exposed gateway tool: component, side-effect classification and
    the optional permission descriptor (present only for side-effecting
    tools)."""

    name: str
    component: str
    side_effecting: bool
    permission: PermissionDescriptor | None


#: Exactly the four tools across the two gateway targets (design › MCP and
#: agents): three product-catalog tools and the caller-scoped notifications
#: read tool.
TOOL_DESCRIPTORS: Final[dict[str, ToolDescriptor]] = {
    "listProductSpecification": ToolDescriptor(
        "listProductSpecification", "product-catalog", False, None
    ),
    "getProductSpecification": ToolDescriptor(
        "getProductSpecification", "product-catalog", False, None
    ),
    "updateProductSpecification": ToolDescriptor(
        "updateProductSpecification",
        "product-catalog",
        True,
        PermissionDescriptor(
            "manageProductSpecification",
            "ProductSpecification",
            "id",
            True,
            "update product specification {id}: set lifecycleStatus={lifecycleStatus}",
        ),
    ),
    "list_my_notifications": ToolDescriptor(
        "list_my_notifications", "notifications", False, None
    ),
}


def get_tool_descriptor(name: str) -> ToolDescriptor | None:
    """Return the descriptor for ``name``, or ``None`` for an unexposed tool."""
    return TOOL_DESCRIPTORS.get(name)
