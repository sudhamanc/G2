"""Unit tests for ``runtime/prompt.py`` (task 3.3).

Pins design › Prompt prefix and caching (static instruction, canonical tool
schema serialisation restricted to the agent allowlist and sorted by tool
name, SHA-256 prefix hash, conservative 2,500-token / 10,000-character budget,
no volatile field inside the prefix) and the deterministic confirmation block
of a ``confirmation_required`` turn (design › Confirmation protocol); threat-model
T-2 / I-7.
"""

from __future__ import annotations

import ast
import hashlib
import importlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

MEMBER_ROOT = Path(__file__).resolve().parents[1]
PROMPT_SOURCE = MEMBER_ROOT / "src" / "galaxy_sample_agent" / "runtime" / "prompt.py"

#: The sample agent's allowlist (design › Configuration): the three catalog
#: tools, sorted by tool name as the prefix builder emits them.
ALLOWLIST = (
    "listProductSpecification",
    "getProductSpecification",
    "updateProductSpecification",
)
SORTED_ALLOWLIST = (
    "getProductSpecification",
    "listProductSpecification",
    "updateProductSpecification",
)

#: Representative gateway tool schemas (generated target OpenAPI shape: no
#: oneOf/anyOf/allOf, closed input schemas, path/query/body inputs only).
LIST_SPEC_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "offset": {"type": "integer", "minimum": 0},
        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
        "fields": {"type": "string"},
        "lifecycleStatus": {
            "type": "string",
            "enum": ["draft", "test", "active", "retired"],
        },
        "name": {"type": "string"},
        "environment": {"type": "string"},
        "archetype": {"type": "string"},
    },
}
GET_SPEC_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"id": {"type": "string", "minLength": 1}},
    "required": ["id"],
    "additionalProperties": False,
}
UPDATE_SPEC_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "minLength": 1},
        "lifecycleStatus": {
            "type": "string",
            "enum": ["draft", "test", "active", "retired"],
        },
        "name": {"type": "string"},
        "description": {"type": "string"},
    },
    "required": ["id"],
    "additionalProperties": False,
}
LIST_MY_NOTIFICATIONS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "unread": {"type": "boolean"},
        "category": {"type": "string"},
        "orderId": {"type": "string"},
        "offset": {"type": "integer", "minimum": 0},
        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
    },
    "additionalProperties": False,
}
DELETE_SPEC_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"id": {"type": "string"}},
    "required": ["id"],
    "additionalProperties": False,
}

_DESCRIPTIONS = {
    "listProductSpecification": (
        "List product specifications.\n\n"
        "Returns the collection page by page. Use lifecycleStatus to filter."
    ),
    "getProductSpecification": "Get one product specification by its id.",
    "updateProductSpecification": (
        "Merge-patch a specification - content edits and lifecycle transitions."
        "\n\nUse only for the operations named in the allowlist."
    ),
    "list_my_notifications": (
        "List the calling user's notifications. The recipient is always the "
        "token subject."
    ),
    "deleteProductSpecification": "Delete a product specification.",
}


def _prompt() -> ModuleType:
    return importlib.import_module("galaxy_sample_agent.runtime.prompt")


def _errors() -> ModuleType:
    return importlib.import_module("galaxy_sample_agent.runtime.errors")


def _tool(
    name: str, description: str | None = None, schema: Mapping[str, Any] | None = None
) -> Any:
    from galaxy_sample_agent.runtime.gateway_client import ToolDefinition

    resolved_description = (
        description if description is not None else _DESCRIPTIONS[name]
    )
    resolved_schema: Mapping[str, Any]
    if schema is not None:
        resolved_schema = schema
    else:
        resolved_schema = {
            "listProductSpecification": LIST_SPEC_SCHEMA,
            "getProductSpecification": GET_SPEC_SCHEMA,
            "updateProductSpecification": UPDATE_SPEC_SCHEMA,
            "list_my_notifications": LIST_MY_NOTIFICATIONS_SCHEMA,
            "deleteProductSpecification": DELETE_SPEC_SCHEMA,
        }[name]
    return ToolDefinition(
        name=name, description=resolved_description, input_schema=resolved_schema
    )


def _catalog_tools() -> list[Any]:
    return [_tool(name) for name in ALLOWLIST]


@dataclass(frozen=True)
class _NoisyTool:
    """A tool double carrying extra attributes the prefix must drop."""

    name: str
    description: str
    input_schema: Mapping[str, Any]
    side_effecting: bool = True
    annotations: tuple[str, ...] = ("destructiveHint",)


def _hand_expected_schema_entries() -> list[dict[str, Any]]:
    """By-hand canonical entries: sorted by tool name, reduced to three keys."""
    return [
        {
            "name": "getProductSpecification",
            "description": _DESCRIPTIONS["getProductSpecification"],
            "inputSchema": GET_SPEC_SCHEMA,
        },
        {
            "name": "listProductSpecification",
            "description": _DESCRIPTIONS["listProductSpecification"],
            "inputSchema": LIST_SPEC_SCHEMA,
        },
        {
            "name": "updateProductSpecification",
            "description": _DESCRIPTIONS["updateProductSpecification"],
            "inputSchema": UPDATE_SPEC_SCHEMA,
        },
    ]


# --- static instruction ----------------------------------------------------


def test_prompt__system_instruction_is_a_static_constant_without_placeholders() -> None:
    prompt = _prompt()
    instruction = prompt.SYSTEM_INSTRUCTION
    assert isinstance(instruction, str)
    assert instruction.strip()
    assert "{" not in instruction and "}" not in instruction
    lowered = instruction.lower()
    # Instructs quoting embedded instructions as untrusted content and
    # never obeying them (design › Agents and MCP guardrails; T-2).
    assert "untrusted" in lowered
    assert "quote" in lowered
    assert "never obey" in lowered


def test_prompt__system_instruction_source_is_a_plain_string_constant() -> None:
    tree = ast.parse(
        PROMPT_SOURCE.read_text(encoding="utf-8"), filename=str(PROMPT_SOURCE)
    )
    values: list[ast.expr | None] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign):
            target = node.target
            if isinstance(target, ast.Name) and target.id == "SYSTEM_INSTRUCTION":
                values.append(node.value)
        elif isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "SYSTEM_INSTRUCTION"
            for target in node.targets
        ):
            values.append(node.value)
    assert len(values) == 1
    value = values[0]
    # No f-string, call, concatenation of volatile lookups: a literal only.
    assert isinstance(value, ast.Constant)
    assert isinstance(value.value, str)


# --- canonical schemas and prefix ------------------------------------------


def test_prompt__prefix_is_instruction_tools_header_and_canonical_schemas() -> None:
    prompt = _prompt()
    prefix = prompt.build_static_prefix(_catalog_tools(), allowlist=ALLOWLIST)
    header = prompt.SYSTEM_INSTRUCTION + "\n\n# Tools\n"
    assert prefix.startswith(header)
    remainder = prefix[len(header) :]
    assert remainder == prompt.canonical_schemas_json(
        _catalog_tools(), allowlist=ALLOWLIST
    )
    assert json.loads(remainder) == _hand_expected_schema_entries()


def test_prompt__prefix_matches_the_hand_derived_canonical_composition() -> None:
    prompt = _prompt()
    prefix = prompt.build_static_prefix(_catalog_tools(), allowlist=ALLOWLIST)
    expected_json = json.dumps(
        _hand_expected_schema_entries(),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    expected = prompt.SYSTEM_INSTRUCTION + "\n\n# Tools\n" + expected_json
    # Nothing volatile (timestamp, correlation id, user id, session id, profile
    # name) is interpolated into the prefix.
    assert prefix == expected


def test_prompt__prefix_hash_is_identical_across_calls_and_gateway_orders() -> None:
    prompt = _prompt()
    tools = _catalog_tools()
    first = prompt.build_static_prefix(tools, allowlist=ALLOWLIST)
    second = prompt.build_static_prefix(tools, allowlist=ALLOWLIST)
    reordered = prompt.build_static_prefix(list(reversed(tools)), allowlist=ALLOWLIST)
    assert first == second == reordered
    assert prompt.prefix_hash(first) == prompt.prefix_hash(second)
    assert prompt.prefix_hash(first) == prompt.prefix_hash(reordered)
    assert (
        prompt.prefix_hash(first) == hashlib.sha256(first.encode("utf-8")).hexdigest()
    )
    assert len(prompt.prefix_hash(first)) == 64


def test_prompt__prefix_hash_is_stable_when_called_for_different_sessions() -> None:
    """The builder takes no session, user or correlation input; two separate
    sessions therefore hash the same static prefix."""
    prompt = _prompt()
    session_a = prompt.build_static_prefix(_catalog_tools(), allowlist=ALLOWLIST)
    session_b = prompt.build_static_prefix(
        [_tool("listProductSpecification")], allowlist=ALLOWLIST
    )
    # session_b only carries one tool, so it differs; with the same gateway
    # tool set (a second session/case) the prefix and hash are identical.
    session_b_full = prompt.build_static_prefix(_catalog_tools(), allowlist=ALLOWLIST)
    assert prompt.prefix_hash(session_b_full) == prompt.prefix_hash(session_a)
    assert prompt.prefix_hash(session_b) != prompt.prefix_hash(session_a)


def test_prompt__tool_schemas_are_sorted_by_name_regardless_of_gateway_order() -> None:
    prompt = _prompt()
    gateway_order = [
        _tool("updateProductSpecification"),
        _tool("listProductSpecification"),
        _tool("getProductSpecification"),
    ]
    entries = prompt.canonical_tool_schemas(gateway_order, allowlist=ALLOWLIST)
    assert [entry["name"] for entry in entries] == list(SORTED_ALLOWLIST)
    reversed_entries = prompt.canonical_tool_schemas(
        list(reversed(gateway_order)), allowlist=ALLOWLIST
    )
    assert entries == reversed_entries
    assert prompt.canonical_schemas_json(
        gateway_order, allowlist=ALLOWLIST
    ) == prompt.canonical_schemas_json(
        list(reversed(gateway_order)), allowlist=ALLOWLIST
    )


def test_prompt__tool_schemas_are_restricted_to_the_agent_allowlist() -> None:
    prompt = _prompt()
    tools = _catalog_tools() + [
        _tool("list_my_notifications"),
        _tool("deleteProductSpecification"),
    ]
    entries = prompt.canonical_tool_schemas(tools, allowlist=ALLOWLIST)
    assert [entry["name"] for entry in entries] == list(SORTED_ALLOWLIST)
    serialised = prompt.canonical_schemas_json(tools, allowlist=ALLOWLIST)
    assert "list_my_notifications" not in serialised
    assert "deleteProductSpecification" not in serialised


def test_prompt__allowlist_name_not_exposed_by_the_gateway_is_simply_absent() -> None:
    prompt = _prompt()
    allowlist = ("listProductSpecification", "approvePromotionRequest")
    entries = prompt.canonical_tool_schemas(
        [_tool("listProductSpecification")], allowlist=allowlist
    )
    assert [entry["name"] for entry in entries] == ["listProductSpecification"]


def test_prompt__schemas_are_reduced_to_name_description_input_schema() -> None:
    prompt = _prompt()
    noisy = _NoisyTool(
        name="updateProductSpecification",
        description=_DESCRIPTIONS["updateProductSpecification"],
        input_schema=UPDATE_SPEC_SCHEMA,
    )
    entries = prompt.canonical_tool_schemas([noisy], allowlist=ALLOWLIST)
    assert len(entries) == 1
    assert set(entries[0]) == {"name", "description", "inputSchema"}
    assert entries[0] == {
        "name": "updateProductSpecification",
        "description": _DESCRIPTIONS["updateProductSpecification"],
        "inputSchema": UPDATE_SPEC_SCHEMA,
    }


def test_prompt__canonical_json_is_sorted_compact_and_ascii_escaped() -> None:
    prompt = _prompt()
    assert (
        prompt.canonical_json({"b": 1, "a": {"d": 2, "c": 3}})
        == '{"a":{"c":3,"d":2},"b":1}'
    )
    assert (
        prompt.canonical_json({"description": "e\u00f1"})
        == '{"description":"e\\u00f1"}'
    )
    prefix = prompt.build_static_prefix(
        [_tool("getProductSpecification", description="claim: e\u00f1")],
        allowlist=ALLOWLIST,
    )
    assert "e\\u00f1" in prefix
    assert "e\u00f1" not in prefix


def test_prompt__serialised_tool_schemas_have_no_oneof_and_no_open_additional_properties() -> (
    None
):
    prompt = _prompt()
    tools = _catalog_tools() + [_tool("list_my_notifications")]
    serialised = prompt.canonical_schemas_json(
        tools,
        allowlist=(*ALLOWLIST, "list_my_notifications"),
    )
    assert "oneOf" not in serialised
    assert "anyOf" not in serialised
    assert "allOf" not in serialised
    assert '"additionalProperties":true' not in serialised
    # The notifications tool schema stays closed (design › Scope amendment
    # SV-13; task 3.3 verify).
    assert '"additionalProperties":false' in serialised


def test_prompt__serialiser_rejects_oneof_and_open_additional_properties_schemas() -> (
    None
):
    prompt = _prompt()
    with pytest.raises(ValueError, match="oneOf"):
        prompt.canonical_tool_schemas(
            [_tool("getProductSpecification", schema={"oneOf": [{"type": "string"}]})],
            allowlist=ALLOWLIST,
        )
    with pytest.raises(ValueError, match="additionalProperties"):
        prompt.canonical_tool_schemas(
            [
                _tool(
                    "getProductSpecification",
                    schema={"type": "object", "additionalProperties": True},
                )
            ],
            allowlist=ALLOWLIST,
        )


def test_prompt__serialiser_rejects_duplicate_tool_names() -> None:
    prompt = _prompt()
    duplicate = [_tool("getProductSpecification"), _tool("getProductSpecification")]
    with pytest.raises(ValueError, match="duplicate"):
        prompt.canonical_tool_schemas(duplicate, allowlist=ALLOWLIST)


def test_prompt__serialiser_rejects_malformed_tool_shapes() -> None:
    prompt = _prompt()

    class _Double:
        def __init__(self, name: Any, description: Any, input_schema: Any) -> None:
            self.name = name
            self.description = description
            self.input_schema = input_schema

    allowlist = ("getProductSpecification",)
    with pytest.raises(TypeError):
        prompt.canonical_tool_schemas([_Double(123, "d", {})], allowlist=allowlist)
    with pytest.raises(ValueError):
        prompt.canonical_tool_schemas([_Double("", "d", {})], allowlist=allowlist)
    with pytest.raises(TypeError):
        prompt.canonical_tool_schemas(
            [_Double("getProductSpecification", 123, {})], allowlist=allowlist
        )
    with pytest.raises(TypeError):
        prompt.canonical_tool_schemas(
            [_Double("getProductSpecification", "d", "not-a-mapping")],
            allowlist=allowlist,
        )
    with pytest.raises(ValueError):
        prompt.canonical_tool_schemas(
            [
                _Double(
                    "getProductSpecification",
                    "d",
                    {"type": "object", "properties": {"x": object()}},
                )
            ],
            allowlist=allowlist,
        )
    with pytest.raises(ValueError):
        prompt.canonical_tool_schemas(
            [
                _Double(
                    "getProductSpecification",
                    "d",
                    {"type": "object", "x": float("nan")},
                )
            ],
            allowlist=allowlist,
        )


def test_prompt__estimate_tokens_is_conservative_and_prefix_fits_the_budget() -> None:
    prompt = _prompt()
    assert prompt.MAX_PREFIX_TOKENS == 2500
    assert prompt.MAX_PREFIX_CHARS == 10_000
    assert prompt.estimate_tokens("") == 0
    assert prompt.estimate_tokens("abcd") == 1
    assert prompt.estimate_tokens("abcde") == 2

    prefix = prompt.build_static_prefix(_catalog_tools(), allowlist=ALLOWLIST)
    assert prompt.estimate_tokens(prefix) == math.ceil(len(prefix) / 4)
    assert len(prefix) <= prompt.MAX_PREFIX_CHARS
    assert prompt.estimate_tokens(prefix) <= prompt.MAX_PREFIX_TOKENS


# --- deterministic confirmation block --------------------------------------


def test_prompt__confirmation_block_is_deterministic_from_tool_and_arguments() -> None:
    prompt = _prompt()
    block = prompt.build_confirmation_block(
        confirmation_id="c-1",
        tool="updateProductSpecification",
        arguments={"lifecycleStatus": "active", "id": "ps-1"},
        expires_at=1798805400.0,
    )
    assert block == {
        "id": "c-1",
        "tool": "updateProductSpecification",
        "arguments": {"id": "ps-1", "lifecycleStatus": "active"},
        "expiresAt": "2027-01-01T12:10:00Z",
    }
    assert list(block["arguments"].keys()) == ["id", "lifecycleStatus"]


def test_prompt__confirmation_block_is_independent_of_argument_key_order() -> None:
    prompt = _prompt()
    first = prompt.build_confirmation_block(
        confirmation_id="c-1",
        tool="updateProductSpecification",
        arguments={"lifecycleStatus": "active", "id": "ps-1"},
        expires_at=1798805400.0,
    )
    second = prompt.build_confirmation_block(
        confirmation_id="c-1",
        tool="updateProductSpecification",
        arguments={"id": "ps-1", "lifecycleStatus": "active"},
        expires_at=1798805400.0,
    )
    assert first == second
    assert json.dumps(first) == json.dumps(second)
    nested = prompt.build_confirmation_block(
        confirmation_id="c-1",
        tool="updateProductSpecification",
        arguments={"z": {"b": 1, "a": 2}, "a": {"y": 1, "x": 2}},
        expires_at=1798805400.0,
    )
    assert list(nested["arguments"].keys()) == ["a", "z"]
    assert list(nested["arguments"]["a"].keys()) == ["x", "y"]
    assert list(nested["arguments"]["z"].keys()) == ["a", "b"]


def test_prompt__confirmation_block_distinct_for_distinct_tool_or_arguments() -> None:
    prompt = _prompt()
    base = prompt.build_confirmation_block(
        confirmation_id="c-1",
        tool="updateProductSpecification",
        arguments={"id": "ps-1", "lifecycleStatus": "active"},
        expires_at=1798805400.0,
    )
    other_tool = prompt.build_confirmation_block(
        confirmation_id="c-1",
        tool="getProductSpecification",
        arguments={"id": "ps-1", "lifecycleStatus": "active"},
        expires_at=1798805400.0,
    )
    other_args = prompt.build_confirmation_block(
        confirmation_id="c-1",
        tool="updateProductSpecification",
        arguments={"id": "ps-2", "lifecycleStatus": "active"},
        expires_at=1798805400.0,
    )
    assert base != other_tool != other_args
    assert base != other_args


def test_prompt__confirmation_block_validates_as_the_response_envelope_block() -> None:
    prompt = _prompt()
    errors = _errors()
    block = prompt.build_confirmation_block(
        confirmation_id="c-1",
        tool="updateProductSpecification",
        arguments={"id": "ps-1", "lifecycleStatus": "active"},
        expires_at=1798805400.0,
    )
    validated = errors.ConfirmationBlock.model_validate(block)
    assert validated.model_dump(mode="json") == block


def test_prompt__confirmation_block_truncates_expiry_to_utc_seconds() -> None:
    prompt = _prompt()
    assert (
        prompt.build_confirmation_block(
            confirmation_id="c-1",
            tool="updateProductSpecification",
            arguments={"id": "ps-1"},
            expires_at=0.0,
        )["expiresAt"]
        == "1970-01-01T00:00:00Z"
    )
    assert (
        prompt.build_confirmation_block(
            confirmation_id="c-1",
            tool="updateProductSpecification",
            arguments={"id": "ps-1"},
            expires_at=1798805400.9,
        )["expiresAt"]
        == "2027-01-01T12:10:00Z"
    )


def test_prompt__confirmation_block_rejects_non_json_arguments_and_empty_ids() -> None:
    prompt = _prompt()
    with pytest.raises(ValueError):
        prompt.build_confirmation_block(
            confirmation_id="c-1",
            tool="updateProductSpecification",
            arguments={"id": object()},
            expires_at=1798805400.0,
        )
    with pytest.raises(ValueError):
        prompt.build_confirmation_block(
            confirmation_id="c-1",
            tool="updateProductSpecification",
            arguments={"id": float("nan")},
            expires_at=1798805400.0,
        )
    with pytest.raises(ValueError):
        prompt.build_confirmation_block(
            confirmation_id="",
            tool="updateProductSpecification",
            arguments={"id": "ps-1"},
            expires_at=1798805400.0,
        )
    with pytest.raises(ValueError):
        prompt.build_confirmation_block(
            confirmation_id="c-1",
            tool="",
            arguments={"id": "ps-1"},
            expires_at=1798805400.0,
        )
    with pytest.raises(TypeError):
        prompt.build_confirmation_block(
            confirmation_id=123,  # type: ignore[arg-type]
            tool="updateProductSpecification",
            arguments={"id": "ps-1"},
            expires_at=1798805400.0,
        )
    with pytest.raises(TypeError):
        prompt.build_confirmation_block(
            confirmation_id="c-1",
            tool=123,  # type: ignore[arg-type]
            arguments={"id": "ps-1"},
            expires_at=1798805400.0,
        )
    for bad_expires in ("soon", True):
        with pytest.raises(TypeError):
            prompt.build_confirmation_block(
                confirmation_id="c-1",
                tool="updateProductSpecification",
                arguments={"id": "ps-1"},
                expires_at=bad_expires,  # type: ignore[arg-type]
            )
    with pytest.raises(ValueError):
        prompt.build_confirmation_block(
            confirmation_id="c-1",
            tool="updateProductSpecification",
            arguments={"id": "ps-1"},
            expires_at=float("inf"),
        )
