"""Task 9.1/9.2/6.6 tests: the MCP tool manifest and the eval cases.

The manifest must match the design table (design › MCP and agents) 1:1 and
every backing operation must exist in the contract; the validation script
(`mcp/validate_manifest.py`) is the single source of that check and is run
here. The five eval cases must exist, be loadable (discoverable by the eval
runner once the ai-agents runtime lands) and reference only tools the manifest
declares.

Task 6.6 adds the revised-spec assertions: `getMyFollowUps` excludes checklist
items, `closeProject` names all three closure refusals (open mandatory closure
items, missing customer acceptance, no closure checklist),
`completeChecklistItem` keeps the acceptance-capture wording, eval case 1 has
no checklist items in follow-ups, and eval case 4 reports
`OpenMandatoryChecklistItems` openItems[] and `MissingCustomerAcceptance` (and
the no-closure-checklist refusal).
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

MCP_DIR = Path(__file__).resolve().parents[1] / "mcp"
EVAL_PATH = MCP_DIR / "evals" / "project-status.eval.json"


def _load_validator() -> Any:
    spec = importlib.util.spec_from_file_location(
        "validate_manifest", MCP_DIR / "validate_manifest.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


validate = _load_validator().validate


def test_manifest_matches_design_table_one_to_one() -> None:
    """The validation script passes: 12 tools, design names/operations/inputs,
    caller-token auth, confirmation flags, contract operationIds."""
    problems = validate()
    assert problems == [], f"manifest violations: {problems}"


def test_manifest_declares_exactly_twelve_tools() -> None:
    manifest = json.loads((MCP_DIR / "tool-manifest.json").read_text())
    tools = manifest["tools"]
    assert len(tools) == 12
    names = [tool["name"] for tool in tools]
    assert len(set(names)) == 12  # no duplicates


def test_side_effecting_tools_require_confirmation() -> None:
    manifest = json.loads((MCP_DIR / "tool-manifest.json").read_text())
    side_effecting = {
        tool["name"] for tool in manifest["tools"] if tool["sideEffecting"]
    }
    assert side_effecting == {
        "claimProject",
        "assignProject",
        "transferProject",
        "recallTask",
        "bypassTask",
        "transferTask",
        "completeChecklistItem",
        "markProjectReadyForExecution",
        "closeProject",
    }
    for tool in manifest["tools"]:
        if tool["sideEffecting"]:
            assert tool["requiresUserConfirmation"] is True


def test_every_tool_carries_the_calling_user_token() -> None:
    manifest = json.loads((MCP_DIR / "tool-manifest.json").read_text())
    assert manifest["authMode"] == "callerToken"
    for tool in manifest["tools"]:
        assert tool["outputHandling"] == "untrusted-render-only"


def test_eval_cases_exist_and_are_discoverable() -> None:
    """The five eval definitions exist, load cleanly and reference only tools
    the manifest declares (discoverable by the eval runner once the
    ai-agents runtime lands — execution deferred, board m-1732)."""
    data: dict[str, Any] = json.loads(EVAL_PATH.read_text())
    assert data["evalSet"] == "project-status"
    assert data["profile"] == "eval"
    cases = data["cases"]
    assert len(cases) == 5
    ids = [case["id"] for case in cases]
    assert len(set(ids)) == 5

    manifest = json.loads((MCP_DIR / "tool-manifest.json").read_text())
    declared = {tool["name"] for tool in manifest["tools"]}
    for case in cases:
        assert case["prompt"], f"case {case['id']} has no prompt"
        assert case["expectedBehavior"], f"case {case['id']} has no behavior"
        assert case["assertions"], f"case {case['id']} has no assertions"
        for call in case.get("expectedToolCalls", []):
            assert call["tool"] in declared, (
                f"case {case['id']} references undeclared tool {call['tool']}"
            )


def test_eval_cases_cover_the_design_scenarios() -> None:
    """The five design eval scenarios are all present (design › MCP and
    agents › Eval cases 1–5)."""
    data: dict[str, Any] = json.loads(EVAL_PATH.read_text())
    ids = {case["id"] for case in data["cases"]}
    assert ids == {
        "followup-aggregation-as-caller",
        "out-of-scope-refusal",
        "bypass-without-reason-asks-for-reason",
        "gate-refusal-names-open-items",
        "read-only-role-refused-side-effecting",
    }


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
