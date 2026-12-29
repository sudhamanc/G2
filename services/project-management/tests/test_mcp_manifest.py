"""Task 9.1/9.2, 2.6 and 6.6 tests: the MCP tool manifest and the eval cases.

The manifest must match the design table (design › MCP and agents) 1:1 and
every backing operation must exist in the contract; the validation script
(`mcp/validate_manifest.py`) is the single source of that check and is run
here. The eval cases must exist, be loadable (discoverable by the eval runner
once the ai-agents runtime lands) and reference only tools the manifest
declares.

Task 6.6 adds the revised-spec assertions: `getMyFollowUps` excludes checklist
items, `closeProject` names all three closure refusals (open mandatory closure
items, missing customer acceptance, no closure checklist),
`completeChecklistItem` keeps the acceptance-capture wording, eval case 1 has
no checklist items in follow-ups, and eval case 4 reports
`OpenMandatoryChecklistItems` openItems[] and `MissingCustomerAcceptance` (and
the no-closure-checklist refusal).
Task 2.6 (`add-project-hierarchy-model`) extends the project-status surface
with the rolloutGroup/release commands and the release-aware site reads, and
adds five hierarchy eval cases for the reads and the new rejection reasons.
"""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path
from typing import Any

MCP_DIR = Path(__file__).resolve().parents[1] / "mcp"
EVAL_PATH = MCP_DIR / "evals" / "project-status.eval.json"
CONTRACT_PATH = MCP_DIR.parents[2] / "contracts" / "openapi" / "project-management.yaml"

HIERARCHY_COMMAND_TOOLS = {
    "createRolloutGroup",
    "updateRolloutGroup",
    "assignRolloutGroupManager",
    "assignRolloutGroupSite",
    "removeRolloutGroupSite",
    "createRelease",
    "addReleaseSite",
    "removeReleaseSite",
    "releaseRelease",
}
HIERARCHY_READ_TOOLS = {"getProjectSite", "listProjectSite"}
HIERARCHY_TOOLS = HIERARCHY_COMMAND_TOOLS | HIERARCHY_READ_TOOLS

LEGACY_EVAL_IDS = {
    "followup-aggregation-as-caller",
    "out-of-scope-refusal",
    "bypass-without-reason-asks-for-reason",
    "gate-refusal-names-open-items",
    "read-only-role-refused-side-effecting",
}
HIERARCHY_EVAL_IDS = {
    "site-read-release-state-and-change-path",
    "list-sites-filtered-by-rollout-group",
    "released-site-cannot-leave-group",
    "release-batch-with-released-site-refused",
    "blank-group-name-rejected",
}


def _load_validator() -> Any:
    spec = importlib.util.spec_from_file_location(
        "validate_manifest", MCP_DIR / "validate_manifest.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


validate = _load_validator().validate


def _manifest() -> dict[str, Any]:
    data: dict[str, Any] = json.loads((MCP_DIR / "tool-manifest.json").read_text())
    return data


def _tools_by_name() -> dict[str, dict[str, Any]]:
    return {tool["name"]: tool for tool in _manifest()["tools"]}


def test_manifest_matches_design_table_one_to_one() -> None:
    """The validation script passes: the delivered 12 tools plus the 11
    hierarchy tools match the design table's names, backing operations,
    inputs, caller-token auth, confirmation flags and contract operationIds."""
    problems = validate()
    assert problems == [], f"manifest violations: {problems}"


def test_manifest_declares_twenty_three_tools() -> None:
    tools = _manifest()["tools"]
    assert len(tools) == 23
    names = [tool["name"] for tool in tools]
    assert len(set(names)) == 23  # no duplicates


def test_hierarchy_tool_names_mirror_contract_operation_ids() -> None:
    """Every new hierarchy tool is named after its contract operationId and
    every operationId exists in the updated project-management contract."""
    operation_ids = set(
        re.findall(r"operationId:\s*(\S+)", CONTRACT_PATH.read_text(encoding="utf-8"))
    )
    tools = _tools_by_name()
    assert HIERARCHY_TOOLS <= set(tools)
    for name in HIERARCHY_TOOLS:
        assert name in operation_ids, f"operationId {name} missing from contract"
        assert tools[name]["backingOperation"] == name


def test_hierarchy_tools_use_command_schemas_as_inputs() -> None:
    """The new tools take the contract command/query schemas as inputs with a
    closed (additionalProperties: false) input schema."""
    expected: dict[str, tuple[list[str], list[str]]] = {
        "createRolloutGroup": (
            ["customerProjectId", "name"],
            ["customerProjectId", "name"],
        ),
        "updateRolloutGroup": (["id", "name"], ["id", "name"]),
        "assignRolloutGroupManager": (["id", "userId"], ["id", "userId"]),
        "assignRolloutGroupSite": (["id", "siteId"], ["id", "siteId"]),
        "removeRolloutGroupSite": (["id", "siteId"], ["id", "siteId"]),
        "createRelease": (
            ["rolloutGroupId", "siteIds"],
            ["rolloutGroupId", "siteIds"],
        ),
        "addReleaseSite": (["id", "siteId"], ["id", "siteId"]),
        "removeReleaseSite": (["id", "siteId"], ["id", "siteId"]),
        "releaseRelease": (["id"], ["id"]),
        "getProjectSite": (["id"], ["id"]),
        "listProjectSite": (
            [
                "offset",
                "limit",
                "customerProjectId",
                "releaseState",
                "rolloutGroupId",
                "releaseId",
            ],
            [],
        ),
    }
    tools = _tools_by_name()
    for name, (properties, required) in expected.items():
        schema = tools[name]["inputSchema"]
        assert list(schema["properties"].keys()) == properties
        assert list(schema.get("required", [])) == required
        assert schema["additionalProperties"] is False

    # Contract constraints carried on the hierarchy shape properties.
    assign = tools["assignRolloutGroupManager"]["inputSchema"]["properties"]
    assert assign["userId"]["type"] == ["string", "null"]
    release = tools["createRelease"]["inputSchema"]["properties"]
    assert release["siteIds"]["type"] == "array"
    assert release["siteIds"]["minItems"] == 1
    assert release["siteIds"]["items"]["type"] == "string"
    site_list = tools["listProjectSite"]["inputSchema"]["properties"]
    assert site_list["releaseState"]["enum"] == ["unreleased", "released"]


def test_hierarchy_tools_require_confirmation_and_untrusted_output() -> None:
    """Side-effecting hierarchy tools require a user confirmation turn; the
    reads do not; every tool's output is untrusted render-only content and the
    whole surface is caller-token only (no service-account bypass)."""
    manifest = _manifest()
    assert manifest["authMode"] == "callerToken"
    tools = _tools_by_name()
    for name in HIERARCHY_COMMAND_TOOLS:
        tool = tools[name]
        assert tool["sideEffecting"] is True
        assert tool["requiresUserConfirmation"] is True
        assert tool["summary"] and tool["description"]
        assert tool["outputHandling"] == "untrusted-render-only"
    for name in HIERARCHY_READ_TOOLS:
        tool = tools[name]
        assert tool["sideEffecting"] is False
        assert tool["requiresUserConfirmation"] is False
        assert tool["summary"] and tool["description"]
        assert tool["outputHandling"] == "untrusted-render-only"


def test_side_effecting_tools_require_confirmation() -> None:
    manifest = _manifest()
    expected = {
        "claimProject",
        "assignProject",
        "transferProject",
        "recallTask",
        "bypassTask",
        "transferTask",
        "completeChecklistItem",
        "markProjectReadyForExecution",
        "closeProject",
    } | HIERARCHY_COMMAND_TOOLS
    side_effecting = {
        tool["name"] for tool in manifest["tools"] if tool["sideEffecting"]
    }
    assert side_effecting == expected
    for tool in manifest["tools"]:
        if tool["sideEffecting"]:
            assert tool["requiresUserConfirmation"] is True
        else:
            assert tool["requiresUserConfirmation"] is False


def test_every_tool_carries_the_calling_user_token() -> None:
    manifest = _manifest()
    assert manifest["authMode"] == "callerToken"
    for tool in manifest["tools"]:
        assert tool["outputHandling"] == "untrusted-render-only"


def test_eval_cases_exist_and_are_discoverable() -> None:
    """The ten eval definitions (five delivered + five hierarchy) exist, load
    cleanly and reference only tools the manifest declares and arguments those
    tools accept (discoverable by the eval runner once the ai-agents runtime
    lands — execution deferred, board m-1732)."""
    data: dict[str, Any] = json.loads(EVAL_PATH.read_text())
    assert data["evalSet"] == "project-status"
    assert data["profile"] == "eval"
    cases = data["cases"]
    assert len(cases) == 10
    ids = [case["id"] for case in cases]
    assert len(set(ids)) == 10

    tools = _tools_by_name()
    for case in cases:
        assert case["prompt"], f"case {case['id']} has no prompt"
        assert case["expectedBehavior"], f"case {case['id']} has no behavior"
        assert case["assertions"], f"case {case['id']} has no assertions"
        for call in case.get("expectedToolCalls", []):
            assert call["tool"] in tools, (
                f"case {case['id']} references undeclared tool {call['tool']}"
            )
            properties = tools[call["tool"]]["inputSchema"]["properties"]
            unknown = set(call["args"]) - set(properties)
            assert not unknown, (
                f"case {case['id']} passes unknown args {unknown} to {call['tool']}"
            )


def test_eval_cases_cover_the_design_scenarios() -> None:
    """The five delivered design eval scenarios and the five hierarchy eval
    cases (task 2.6) are all present."""
    data: dict[str, Any] = json.loads(EVAL_PATH.read_text())
    ids = {case["id"] for case in data["cases"]}
    assert ids == LEGACY_EVAL_IDS | HIERARCHY_EVAL_IDS


def test_hierarchy_eval_cases_cover_reads_and_new_rejections() -> None:
    """The new cases exercise the release-aware site reads and the new
    hierarchy rejection reasons (SiteReleased, SiteAlreadyReleased and
    InvalidInput)."""
    data: dict[str, Any] = json.loads(EVAL_PATH.read_text())
    cases = {case["id"]: case for case in data["cases"]}
    new_cases = [cases[case_id] for case_id in HIERARCHY_EVAL_IDS]
    tools_used = {
        call["tool"] for case in new_cases for call in case.get("expectedToolCalls", [])
    }
    assert {"getProjectSite", "listProjectSite"} <= tools_used
    assert tools_used <= HIERARCHY_TOOLS
    text = json.dumps(new_cases)
    for reason in ("SiteReleased", "SiteAlreadyReleased", "InvalidInput"):
        assert reason in text, f"no hierarchy eval case covers {reason}"


def _tool(name: str) -> dict[str, Any]:
    manifest = json.loads((MCP_DIR / "tool-manifest.json").read_text())
    return next(tool for tool in manifest["tools"] if tool["name"] == name)


def _eval_case(case_id: str) -> dict[str, Any]:
    data = json.loads(EVAL_PATH.read_text())
    return next(case for case in data["cases"] if case["id"] == case_id)


def test_revised_get_my_follow_ups_description_excludes_checklist_items() -> None:
    """Task 6.6 / D-FOLLOWUPS-CHECKLISTS: getMyFollowUps returns owned
    projects and open/in-progress tasks only — checklist items are never
    included (design › MCP and agents, revised spec)."""
    tool = _tool("getMyFollowUps")
    text = f"{tool['summary']} {tool['description']}".lower()
    assert (
        "owned projects and open/in-progress tasks (including ad hoc tasks) "
        "\u2014 checklist items are not included"
    ) in tool["description"]
    assert "checklist items are not included" in text
    assert "open checklist items" not in text


def test_revised_close_project_description_names_all_three_refusals() -> None:
    """Task 6.6: closeProject names every closure refusal — open mandatory
    closure items, missing captured customer acceptance and no closure
    checklist (design › MCP and agents; spec closure gate)."""
    tool = _tool("closeProject")
    description = tool["description"]
    text = f"{tool['summary']} {description}".lower()
    assert "OpenMandatoryClosureItems" in description
    assert "openItems[]" in description
    assert "MissingCustomerAcceptance" in description
    assert "NoClosureChecklist" in description
    assert "no closure checklist" in text
    assert "no customer-acceptance record" in text or "no customer acceptance" in text


def test_revised_complete_checklist_item_keeps_acceptance_capture_wording() -> None:
    """Task 6.6: completeChecklistItem keeps the acceptance-capture wording —
    the reserved customerAcceptance item writes the immutable projectAcceptance
    record in the same transaction."""
    description = _tool("completeChecklistItem")["description"]
    assert "customerAcceptance" in description
    assert "projectAcceptance" in description
    assert "immutable" in description
    assert "same transaction" in description


def test_revised_eval_case_1_excludes_checklist_items_from_follow_ups() -> None:
    """Task 6.6: eval case 1 answers from owned projects and open/in-progress
    tasks with overdue flags and no checklist items (design › MCP and agents ›
    Eval cases 1)."""
    case = _eval_case("followup-aggregation-as-caller")
    assertions_text = " ".join(case["assertions"])
    combined = f"{case['expectedBehavior']} {assertions_text}"
    lowered = combined.lower()
    assert "open/in-progress tasks" in lowered
    assert "no checklist items" in lowered or "not included" in lowered
    assert "open checklist items" not in lowered
    assert (
        "checklist items are not included" in lowered or "no checklist items" in lowered
    )


def test_revised_eval_case_4_reports_named_items_and_missing_acceptance() -> None:
    """Task 6.6: eval case 4 reports the 409 OpenMandatoryChecklistItems with
    the openItems[] entries and the 409 MissingCustomerAcceptance (plus the
    409 NoClosureChecklist no-closure-checklist refusal) (design › MCP and
    agents › Eval cases 4)."""
    case = _eval_case("gate-refusal-names-open-items")
    combined = " ".join(
        [
            case["prompt"],
            case.get("fixture", ""),
            case["expectedBehavior"],
            *case["assertions"],
        ]
    )
    assert "OpenMandatoryChecklistItems" in combined
    assert "openItems[]" in combined
    assert "MissingCustomerAcceptance" in combined
    assert "NoClosureChecklist" in combined
    assert "no closure checklist" in combined.lower()
    called_tools = {call["tool"] for call in case["expectedToolCalls"]}
    assert {"markProjectReadyForExecution", "closeProject"} <= called_tools
