"""Validate the project-management MCP tool manifest (tasks 9.1 and 2.6).

Checks the manifest against the design table (design › MCP and agents) 1:1:
the 12 delivered tools followed by the 11 hierarchy tools added by
add-project-hierarchy-model (rolloutGroup/release commands plus the
release-aware site reads):

1. exactly the 23 tools, in the design's order, with the design's names;
2. each tool's backing operation matches the design table;
3. each tool's inputs match the design table (names + required flags) and its
   input schema is closed (``additionalProperties: false``);
4. every tool carries the CALLING user's token (authMode ``callerToken``,
   no service-account bypass — HLD Security / threat-model S14/E2);
5. the side-effecting set (the 9 delivered mutating tools and the 9 hierarchy
   command tools) requires an explicit user confirmation turn;
6. every backing operationId exists in
   ``contracts/openapi/project-management.yaml``;
7. every tool declares its output as untrusted render-only content
   (threat-model S14/B7 prompt-injection rule);
8. the tools whose LLM-facing text changed for the revised spec carry the
   required wording (task 6.6 — ``getMyFollowUps`` excludes checklist items,
   ``closeProject`` names all three closure refusals, ``completeChecklistItem``
   keeps the acceptance-capture wording).

Runnable standalone (``uv run python mcp/validate_manifest.py``) and from the
test suite (``tests/test_mcp_manifest.py``). Exits non-zero with a message on
any violation.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

MCP_DIR = Path(__file__).resolve().parent
MANIFEST_PATH = MCP_DIR / "tool-manifest.json"
CONTRACT_PATH = MCP_DIR.parents[2] / "contracts" / "openapi" / "project-management.yaml"

# The design table (design › MCP and agents), transcribed 1:1:
# (tool, backing operation, inputs, side-effecting)
DESIGN_TABLE: list[tuple[str, str, tuple[str, ...], bool]] = [
    ("getUnassignedQueue", "listUnassignedQueue", ("offset", "limit"), False),
    ("claimProject", "claimCustomerProject", ("projectId",), True),
    (
        "assignProject",
        "assignCustomerProject",
        ("projectId", "targetOwnerUserId"),
        True,
    ),
    (
        "transferProject",
        "transferCustomerProject",
        ("projectId", "targetOwnerUserId"),
        True,
    ),
    ("recallTask", "recallProjectTask", ("taskId",), True),
    ("bypassTask", "bypassProjectTask", ("taskId", "reason"), True),
    ("transferTask", "transferProjectTask", ("taskId", "targetOwnerUserId"), True),
    (
        "completeChecklistItem",
        "completeProjectChecklistItem",
        ("checklistItemId", "evidenceReference"),
        True,
    ),
    (
        "markProjectReadyForExecution",
        "markProjectReadyForExecution",
        ("projectId",),
        True,
    ),
    ("closeProject", "patchCustomerProject", ("projectId",), True),
    ("getOverdueTasks", "listOverdueTask", ("offset", "limit"), False),
    ("getMyFollowUps", "listMyFollowUps", (), False),
    # add-project-hierarchy-model (task 2.6): rolloutGroup/release commands
    # and the release-aware site reads. Tool names mirror the contract
    # operationIds; inputs are the command/query schemas.
    (
        "createRolloutGroup",
        "createRolloutGroup",
        ("customerProjectId", "name"),
        True,
    ),
    ("updateRolloutGroup", "updateRolloutGroup", ("id", "name"), True),
    (
        "assignRolloutGroupManager",
        "assignRolloutGroupManager",
        ("id", "userId"),
        True,
    ),
    (
        "assignRolloutGroupSite",
        "assignRolloutGroupSite",
        ("id", "siteId"),
        True,
    ),
    (
        "removeRolloutGroupSite",
        "removeRolloutGroupSite",
        ("id", "siteId"),
        True,
    ),
    ("createRelease", "createRelease", ("rolloutGroupId", "siteIds"), True),
    ("addReleaseSite", "addReleaseSite", ("id", "siteId"), True),
    ("removeReleaseSite", "removeReleaseSite", ("id", "siteId"), True),
    ("releaseRelease", "releaseRelease", ("id",), True),
    ("getProjectSite", "getProjectSite", ("id",), False),
    (
        "listProjectSite",
        "listProjectSite",
        (
            "offset",
            "limit",
            "customerProjectId",
            "releaseState",
            "rolloutGroupId",
            "releaseId",
        ),
        False,
    ),
]

# Inputs the design marks optional (everything else is required). Optional
# query filters that are required in another command's body are declared per
# tool so a required field is never weakened by a same-named filter.
OPTIONAL_INPUTS = {"offset", "limit", "evidenceReference"}
OPTIONAL_INPUTS_BY_TOOL: dict[str, frozenset[str]] = {
    "listProjectSite": frozenset(
        {"customerProjectId", "releaseState", "rolloutGroupId", "releaseId"}
    ),
}

# Revised-spec LLM-facing wording the manifest must carry (task 6.6; design ›
# MCP and agents; D-FOLLOWUPS-CHECKLISTS and the closure gate refusals).
REQUIRED_DESCRIPTION_TERMS: dict[str, tuple[str, ...]] = {
    "getMyFollowUps": (
        "owned projects and open/in-progress tasks (including ad hoc tasks)",
        "checklist items are not included",
    ),
    "closeProject": (
        "NoClosureChecklist",
        "OpenMandatoryClosureItems",
        "openItems[]",
        "MissingCustomerAcceptance",
    ),
    "completeChecklistItem": (
        "customerAcceptance",
        "projectAcceptance",
        "immutable",
        "same transaction",
    ),
}

# Wording the revised spec removed: follow-ups no longer include checklist
# items (D-FOLLOWUPS-CHECKLISTS).
FORBIDDEN_DESCRIPTION_TERMS: dict[str, tuple[str, ...]] = {
    "getMyFollowUps": ("open checklist items",),
}


def _load_manifest() -> dict[str, Any]:
    with MANIFEST_PATH.open(encoding="utf-8") as fh:
        manifest: dict[str, Any] = json.load(fh)
    return manifest


def _contract_operation_ids() -> set[str]:
    text = CONTRACT_PATH.read_text(encoding="utf-8")
    return set(re.findall(r"operationId:\s*(\S+)", text))


def validate() -> list[str]:
    """Return the list of violations (empty when the manifest is valid)."""
    problems: list[str] = []
    manifest = _load_manifest()

    if manifest.get("authMode") != "callerToken":
        problems.append(
            "manifest authMode must be 'callerToken' (every call carries the "
            "calling user's Cognito token; no service-account bypass)"
        )

    tools = manifest.get("tools")
    if not isinstance(tools, list):
        return problems + ["manifest 'tools' must be a list"]

    if len(tools) != len(DESIGN_TABLE):
        problems.append(
            f"manifest lists {len(tools)} tools; the design table has {len(DESIGN_TABLE)}"
        )

    operation_ids = _contract_operation_ids()

    for index, (name, operation, inputs, side_effecting) in enumerate(DESIGN_TABLE):
        if index >= len(tools):
            problems.append(f"missing tool '{name}' (design table row {index + 1})")
            continue
        tool = tools[index]
        if not isinstance(tool, dict):
            problems.append(f"tool row {index + 1} is not an object")
            continue
        if tool.get("name") != name:
            problems.append(
                f"tool {index + 1}: name '{tool.get('name')}' != design '{name}'"
            )
        if tool.get("backingOperation") != operation:
            problems.append(
                f"tool '{name}': backingOperation '{tool.get('backingOperation')}' "
                f"!= design '{operation}'"
            )
        elif operation not in operation_ids:
            problems.append(
                f"tool '{name}': backing operationId '{operation}' not found in "
                "contracts/openapi/project-management.yaml"
            )
        if tool.get("sideEffecting") is not side_effecting:
            problems.append(
                f"tool '{name}': sideEffecting '{tool.get('sideEffecting')}' "
                f"!= design {side_effecting}"
            )
        if side_effecting and tool.get("requiresUserConfirmation") is not True:
            problems.append(
                f"side-effecting tool '{name}' must require an explicit user "
                "confirmation turn"
            )
        if not side_effecting and tool.get("requiresUserConfirmation") is not False:
            problems.append(f"read-only tool '{name}' must not require confirmation")

        schema = tool.get("inputSchema")
        if not isinstance(schema, dict):
            problems.append(f"tool '{name}': inputSchema missing")
            continue
        if schema.get("additionalProperties") is not False:
            problems.append(
                f"tool '{name}': inputSchema must be closed "
                "(additionalProperties: false — closed command schemas)"
            )
        properties = schema.get("properties")
        if not isinstance(properties, dict):
            problems.append(f"tool '{name}': inputSchema.properties missing")
            continue
        declared = tuple(properties.keys())
        if declared != inputs:
            problems.append(f"tool '{name}': inputs {declared} != design {inputs}")
        required = tuple(schema.get("required", ()))
        optional = set(OPTIONAL_INPUTS) | set(OPTIONAL_INPUTS_BY_TOOL.get(name, ()))
        expected_required = tuple(i for i in inputs if i not in optional)
        if required != expected_required:
            problems.append(
                f"tool '{name}': required {required} != design {expected_required}"
            )
        if not tool.get("summary") or not tool.get("description"):
            problems.append(
                f"tool '{name}': LLM-facing summary/description text missing"
            )
        description = str(tool.get("description", ""))
        for term in REQUIRED_DESCRIPTION_TERMS.get(name, ()):
            if term not in description:
                problems.append(
                    f"tool '{name}': description must contain {term!r} "
                    "(revised spec / design › MCP and agents)"
                )
        description_text = f"{tool.get('summary', '')} {description}".lower()
        for term in FORBIDDEN_DESCRIPTION_TERMS.get(name, ()):
            if term in description_text:
                problems.append(
                    f"tool '{name}': description must not say {term!r} "
                    "(revised spec / D-FOLLOWUPS-CHECKLISTS)"
                )

    # Every tool must declare its output untrusted (render, never execute).
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        if tool.get("outputHandling") != "untrusted-render-only":
            problems.append(
                f"tool '{tool.get('name')}': outputHandling must be "
                "'untrusted-render-only' (threat-model S14/B7)"
            )

    return problems


def main() -> int:
    problems = validate()
    if problems:
        for problem in problems:
            print(f"FAIL: {problem}", file=sys.stderr)
        return 1
    print(f"OK: {len(DESIGN_TABLE)} tools match the design table 1:1")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
