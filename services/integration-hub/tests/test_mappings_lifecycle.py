"""Mapping CRUD/lifecycle tests (task 4.3, design §3.6/§7).

The spec scenarios: "Agent-proposed mapping requires activation", "A new
mapping version does not mutate the old one", "Edit a mapping without
deploy" — plus activate-non-proposed → 409 and retire-with-no-active → 409.
"""

from __future__ import annotations

from typing import Any

import pytest
from galaxy_common import TmfApiError, TmfErrorKind

from integration_hub import mappings
from tests.conftest import FakeDSQL, seed_mapping, seed_system


@pytest.fixture
def db(hub_env: dict[str, Any]) -> FakeDSQL:
    seed_system(hub_env["db"])
    return hub_env["db"]


def test_create_proposed_mapping(db: FakeDSQL) -> None:
    resource = mappings.create_mapping(
        {
            "id": "cosmos-activate-req",
            "systemId": "cosmos",
            "direction": "request",
            "description": "Proposed by the onboarding agent",
            "expression": '{"serviceType": productType}',
        },
        actor="agent-1",
    )
    assert resource["status"] == "proposed"
    assert resource["version"] == 1
    assert resource["@type"] == "Mapping"


def test_proposed_mapping_is_not_used_by_calls(db: FakeDSQL) -> None:
    """Spec: calls do not use a proposed mapping until activated."""
    mappings.create_mapping(
        {
            "id": "cosmos-req",
            "systemId": "cosmos",
            "direction": "request",
            "expression": "$",
        },
        actor="agent-1",
    )
    with pytest.raises(mappings.MappingNotActiveError):
        mappings.resolve_active_mapping("cosmos-req")


def test_activation_takes_effect_on_next_resolution(db: FakeDSQL) -> None:
    """Spec: "Edit a mapping without deploy" — activation takes effect on the
    next call resolution (no cache)."""
    mappings.create_mapping(
        {
            "id": "cosmos-req",
            "systemId": "cosmos",
            "direction": "request",
            "expression": "$",
        },
        actor="agent-1",
    )
    mappings.activate_mapping("cosmos-req", actor="engineer-1")
    resolved = mappings.resolve_active_mapping("cosmos-req")
    assert resolved["status"] == "active"


def test_new_version_does_not_mutate_the_old_one(db: FakeDSQL) -> None:
    """Spec: both versions readable with their own content; calls use only
    the active version."""
    mappings.create_mapping(
        {
            "id": "map-1",
            "systemId": "cosmos",
            "direction": "request",
            "expression": '{"v": 1}',
            "status": "active",
        },
        actor="engineer-1",
    )
    new_version = mappings.create_mapping_version(
        "map-1", {"expression": '{"v": 2}'}, actor="engineer-1"
    )
    assert new_version["version"] == 2
    assert new_version["status"] == "proposed"
    # The active version is untouched.
    active = mappings.get_mapping("map-1")
    assert active["version"] == 1
    assert active["expression"] == '{"v": 1}'
    # The new version is readable with its own content.
    specific = mappings.get_mapping("map-1", version=2)
    assert specific["expression"] == '{"v": 2}'
    # Calls still resolve the active version.
    assert mappings.resolve_active_mapping("map-1")["expression"] == '{"v": 1}'
    # Activating v2 switches the call-time resolution.
    mappings.activate_mapping("map-1", version=2, actor="engineer-1")
    assert mappings.resolve_active_mapping("map-1")["expression"] == '{"v": 2}'
    # Both versions remain readable.
    assert mappings.get_mapping("map-1", version=1)["status"] == "retired"


def test_invalid_expression_is_rejected_and_active_stays(db: FakeDSQL) -> None:
    """Spec: an invalid mapping expression is rejected; the previously active
    version remains active."""
    mappings.create_mapping(
        {
            "id": "map-2",
            "systemId": "cosmos",
            "direction": "request",
            "expression": '{"ok": true}',
            "status": "active",
        },
        actor="engineer-1",
    )
    with pytest.raises(TmfApiError) as excinfo:
        mappings.create_mapping_version(
            "map-2", {"expression": '{"unclosed": '}, actor="engineer-1"
        )
    assert excinfo.value.reason == "InvalidMappingExpression"
    assert mappings.get_mapping("map-2")["expression"] == '{"ok": true}'


def test_activate_non_proposed_is_a_state_conflict(db: FakeDSQL) -> None:
    mappings.create_mapping(
        {
            "id": "map-3",
            "systemId": "cosmos",
            "direction": "request",
            "expression": "$",
            "status": "active",
        },
        actor="engineer-1",
    )
    with pytest.raises(TmfApiError) as excinfo:
        mappings.activate_mapping("map-3", version=1, actor="engineer-1")
    assert excinfo.value.kind == TmfErrorKind.STATE_CONFLICT


def test_retire_with_no_active_is_a_state_conflict(db: FakeDSQL) -> None:
    mappings.create_mapping(
        {
            "id": "map-4",
            "systemId": "cosmos",
            "direction": "request",
            "expression": "$",
        },
        actor="agent-1",
    )
    with pytest.raises(TmfApiError) as excinfo:
        mappings.retire_mapping("map-4", actor="engineer-1")
    assert excinfo.value.kind == TmfErrorKind.STATE_CONFLICT


def test_retire_active_version(db: FakeDSQL) -> None:
    mappings.create_mapping(
        {
            "id": "map-5",
            "systemId": "cosmos",
            "direction": "request",
            "expression": "$",
            "status": "active",
        },
        actor="engineer-1",
    )
    retired = mappings.retire_mapping("map-5", actor="engineer-1")
    assert retired["status"] == "retired"
    with pytest.raises(mappings.MappingNotActiveError):
        mappings.resolve_active_mapping("map-5")


def test_mapping_ref_forms_resolve(db: FakeDSQL) -> None:
    """Operation refs accept a bare mapping id or ``<systemId>/<mappingId>``."""
    seed_mapping(db, mapping_id="cosmos-resp", system_id="cosmos", direction="response")
    assert mappings.resolve_active_mapping("cosmos-resp")["id"] == "cosmos-resp"
    assert mappings.resolve_active_mapping("cosmos/cosmos-resp")["id"] == "cosmos-resp"


def test_duplicate_mapping_id_is_a_state_conflict(db: FakeDSQL) -> None:
    payload = {
        "id": "map-6",
        "systemId": "cosmos",
        "direction": "request",
        "expression": "$",
    }
    mappings.create_mapping(payload, actor="engineer-1")
    with pytest.raises(TmfApiError) as excinfo:
        mappings.create_mapping(payload, actor="engineer-1")
    assert excinfo.value.kind == TmfErrorKind.STATE_CONFLICT


def test_unknown_system_reference(db: FakeDSQL) -> None:
    with pytest.raises(TmfApiError) as excinfo:
        mappings.create_mapping(
            {
                "id": "map-7",
                "systemId": "telepathy",
                "direction": "request",
                "expression": "$",
            },
            actor="engineer-1",
        )
    assert excinfo.value.reason == "UnknownReference"
