"""Task 9.1/9.2 tests: the MCP tool manifest and the eval cases.

The manifest must match the design table (design › MCP and agents) 1:1 and
every backing operation must exist in the contract; the validation script
(`mcp/validate_manifest.py`) is the single source of that check and is run
here. The five eval cases must exist, be loadable (discoverable by the eval
runner once the ai-agents runtime lands) and reference only tools the manifest
declares.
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
