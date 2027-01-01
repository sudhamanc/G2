"""Security suite: assign-projects-through-user-groups (task 9.3).

Real-Cedar (``cedarpy``) verification of the deployed policy text and the
real router decisions over ``tests/contract/project_management_wsgi.py``
(extended by task 8.2), plus the deletion-guard security leg over the
identity-access WSGI harness and the static no-publishing-key checks.

Part A — the policy-text matrix over the deployed statements (identity stack
``adminFullAccess`` + the fifteen project-management-stack permits relevant
to assignment: the delivered eleven + the five additive group-queue /
assignment-target permits and the two ``has``-guards, drift-guarded against
the stack source):

- the five new permits carry ``principal is User``; ``GroupTarget`` appears in
  no permit (admin-only via ``adminFullAccess``); policy count 20 (5 new);
- claim of a group-owned row: a member ALLOWs; a non-member covering PM, a
  non-member group admin and a caller with no membership deny;
- the claim call omits ``targetUserGroups`` so it cannot match the assignment
  permit; a plain member's assign/transfer carries ``targetUserGroups`` and
  cannot match the claim permit (m-5834);
- group admin assign to a member ALLOWs; to a non-member, outside their
  groups or on a person-owned project denies;
- member group-queue read (named and collection) ALLOWs; an outsider denies;
- group admin ``readAssignmentTarget`` for the owning group ALLOWs; a member
  denies; ``GroupTarget`` denies for PGM and group admin; a PGM on a
  group-target rule denies; admin ALLOWs;
- an omitted ``targetOwner`` on ``ProjectRecord`` denies (not an evaluation
  error); ``internalReadOnly`` denies on every mutation and on the group queue;
  M2M ``Client`` denies on every new decision.

Part B — router decisions with the real Cedar engine wired into the real
policy helper and the real router (``RealCedarPolicyClient`` over the
project-management harness): the ISS-1 / ADV-1 / ADV-7 claim refusal (403,
owner unchanged, no history/outbox/event, message without the group's
identity), the m-5834 member assign/transfer denial, the group-admin matrix
and removals, the queue read with no project access, the eligible-target reads
and disclosures, the PGM group-target rule denial and admin allow, the
non-owner transfer, the omitted ``targetOwner`` task reassignment denial,
policy/directory outage 503 fail closed, the no-event refusal and the M2M
denial on every new route.

Part C — the deletion guard: 409/503 delete nothing, no audit row, the SSM
base-URL allowlist refuses every malformed shape with no request and no token
sent (ADV-3), and the runtime config/bundle carries no publishing key.

Run (from the repository root)::

    uv run --with cedarpy pytest tests/security/test_assign_through_groups.py -q
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))

# The harness import MUST come first (service path, env, caller injection).
from project_management_wsgi import (  # noqa: I001
    ADMIN_CALLER,
    CUSTOMER_A,
    CUSTOMER_B,
    DUE_TS,
    GROUP_ADMIN_CALLER,
    GROUP_ADMIN_SUB,
    GROUP_G1_ID,
    GROUP_G1_NAME,
    GROUP_G2_ID,
    GROUP_G2_NAME,
    GROUP_MEMBER_CALLER,
    GROUP_MEMBER_SUB,
    IDEMPOTENCY_TABLE,
    INTERNAL_READ_ONLY_CALLER,
    PGM_CALLER,
    PM_CALLER,
    PM_M2M_CALLER,
    PM_SECOND_SUB,
    PROJ_A_ID,
    SEED_TS,
    call,
    caller_injection,
    dsql,
    idempotency_table_env,
    published_envelopes,
    reset_harness,
    seed_directory_user,
    seed_group,
    seed_group_project,
    seed_project,
    seed_rows,
    set_caller,
    table_rows,
)
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult
from project_management import deps

BASE = "/tmf-api/projectManagement/v5"
CUSTOMER_PROJECTS = f"{BASE}/customerProject"
PROJECT_TASKS = f"{BASE}/projectTask"
GROUP_QUEUE = f"{BASE}/groupQueue"
ASSIGNMENT_TARGET = f"{BASE}/assignmentTarget"
ASSIGNMENT_RULES = f"{BASE}/projectAssignmentRule"
UNASSIGNED_QUEUE = f"{BASE}/unassignedQueue"
MISSING_UUID = "00000000-0000-4000-8000-000000000001"

PM_SECOND_CALLER = Caller(
    kind="user", subject=PM_SECOND_SUB, roles=("customerProjectManager",)
)

_TMF_ERROR_KEYS = {"code", "reason", "message", "status", "@baseType", "@schemaLocation"}


def _cedarpy() -> Any:
    try:
        import cedarpy

        return cedarpy
    except ImportError:
        return None


pytestmark = pytest.mark.skipif(
    _cedarpy() is None,
    reason="real-Cedar verification needs cedarpy: uv run --with cedarpy pytest tests/security",
)


# ===========================================================================
# A. The deployed policy text (mirrors infra/lib/identity-stack.ts
# adminFullAccess + infra/lib/project-management-stack.ts; drift-guarded by
# test_cedar_policy_text_matches_the_stacks)
# ===========================================================================

_DEPLOYED_POLICY_TEXT = """
permit(principal, action, resource) when { principal is User && principal.roles.contains("admin") };
permit(principal, action == GalaxyIdentity::Action::"readProjectData", resource)
  when { principal is User && resource is ProjectCollection
    && (principal.roles.contains("customerProjectManager") || principal.roles.contains("programManager")) };
permit(principal, action == GalaxyIdentity::Action::"readProjectData", resource)
  when { principal is User && resource is ProjectRecord
    && (principal.roles.contains("customerProjectManager") || principal.roles.contains("programManager"))
    && context.assignedCustomers.contains(context.targetCustomer) };
permit(principal, action == GalaxyIdentity::Action::"manageProjectData", resource)
  when { principal is User && resource is ProjectRecord
    && (principal.roles.contains("customerProjectManager") || principal.roles.contains("orderOperations") || principal.roles.contains("programManager"))
    && context.assignedCustomers.contains(context.targetCustomer) };
permit(principal, action in [
    GalaxyIdentity::Action::"readProjectData",
    GalaxyIdentity::Action::"manageProjectAssignment"
  ], resource)
  when { principal is User && resource is UnassignedQueue
    && (principal.roles.contains("customerProjectManager") || principal.roles.contains("programManager") || principal.roles.contains("admin")) };
permit(principal, action == GalaxyIdentity::Action::"manageProjectAssignment", resource)
  when { principal is User && resource is ProjectRecord && context has targetOwner &&
    ((principal.roles.contains("customerProjectManager")
      && context.targetOwner == principal.sub
      && context.assignedCustomers.contains(context.targetCustomer))
    || (principal.roles.contains("programManager")
      && context.supervisedPMs.contains(context.targetOwner))) };
permit(principal, action == GalaxyIdentity::Action::"manageProjectAssignment", resource)
  when { principal is User && resource is ProjectAssignmentRule
    && principal.roles.contains("programManager")
    && context.assignedCustomers.contains(context.targetCustomer)
    && context has targetUserId
    && context.supervisedPMs.contains(context.targetUserId) };
permit(principal, action == GalaxyIdentity::Action::"manageProjectAssignment", resource)
  when { principal is User && resource is ProjectAssignmentRule
    && (principal.roles.contains("programManager") || principal.roles.contains("admin"))
    && !(context has targetCustomer) && !(context has targetUserId) };
permit(principal, action == GalaxyIdentity::Action::"manageProjectAssignment", resource)
  when { principal is User && resource is ProjectChecklistTemplate
    && (principal.roles.contains("admin") || principal.roles.contains("programManager")) };
permit(principal, action == GalaxyIdentity::Action::"readProjectData", resource)
  when { principal is User
    && (resource is ProjectCollection || resource is ProjectRecord)
    && principal.roles.contains("internalReadOnly") };
permit(principal, action == GalaxyIdentity::Action::"readProjectData", resource)
  when { principal is User && resource is MyFollowUps };
permit(principal is User, action == GalaxyIdentity::Action::"manageProjectAssignment", resource)
  when { resource is GroupQueue
    && context has targetGroup
    && context has administeredGroups
    && context has targetUserGroups
    && context.administeredGroups.contains(context.targetGroup)
    && context.targetUserGroups.contains(context.targetGroup) };
permit(principal is User, action == GalaxyIdentity::Action::"manageProjectAssignment", resource)
  when { resource is GroupQueue
    && context has targetGroup
    && context has memberGroups
    && !(context has targetUserGroups)
    && context.memberGroups.contains(context.targetGroup) };
permit(principal is User, action == GalaxyIdentity::Action::"readProjectData", resource)
  when { resource is GroupQueue
    && context has targetGroup
    && ((context has administeredGroups && context.administeredGroups.contains(context.targetGroup))
      || (context has memberGroups && context.memberGroups.contains(context.targetGroup))) };
permit(principal is User, action == GalaxyIdentity::Action::"readProjectData", resource)
  when { resource is GroupQueue
    && !(context has targetGroup)
    && ((context has administeredGroups && !context.administeredGroups.isEmpty())
      || (context has memberGroups && !context.memberGroups.isEmpty())) };
permit(principal is User, action == GalaxyIdentity::Action::"readAssignmentTarget", resource)
  when { resource is AssignmentTarget
    && context has targetGroup
    && context has administeredGroups
    && context.administeredGroups.contains(context.targetGroup) };
"""

#: The Cedar reference schema (identity stack entityTypes/actions for the
#: resource types this suite exercises; validation is OFF in the deployed
#: store, so the engine evaluates the policy text schema-free).
_CEDAR_SCHEMA = {
    "GalaxyIdentity": {
        "entityTypes": {
            "User": {
                "shape": {
                    "type": "Record",
                    "attributes": {
                        "roles": {"type": "Set", "element": {"type": "String"}},
                        "sub": {"type": "String", "required": False},
                    },
                }
            },
            "Client": {"shape": {"type": "Record", "attributes": {}}},
            "ProjectCollection": {"shape": {"type": "Record", "attributes": {}}},
            "ProjectRecord": {"shape": {"type": "Record", "attributes": {}}},
            "UnassignedQueue": {"shape": {"type": "Record", "attributes": {}}},
            "ProjectAssignmentRule": {"shape": {"type": "Record", "attributes": {}}},
            "ProjectChecklistTemplate": {"shape": {"type": "Record", "attributes": {}}},
            "MyFollowUps": {"shape": {"type": "Record", "attributes": {}}},
            "GroupQueue": {"shape": {"type": "Record", "attributes": {}}},
            "GroupTarget": {"shape": {"type": "Record", "attributes": {}}},
            "AssignmentTarget": {"shape": {"type": "Record", "attributes": {}}},
        },
        "actions": {
            "readProjectData": {
                "appliesTo": {
                    "principalTypes": ["User", "Client"],
                    "resourceTypes": [
                        "ProjectCollection",
                        "ProjectRecord",
                        "UnassignedQueue",
                        "MyFollowUps",
                        "GroupQueue",
                    ],
                }
            },
            "manageProjectData": {
                "appliesTo": {
                    "principalTypes": ["User"],
                    "resourceTypes": ["ProjectRecord"],
                }
            },
            "manageProjectAssignment": {
                "appliesTo": {
                    "principalTypes": ["User"],
                    "resourceTypes": [
                        "ProjectRecord",
                        "ProjectAssignmentRule",
                        "ProjectChecklistTemplate",
                        "UnassignedQueue",
                        "GroupQueue",
                        "GroupTarget",
                    ],
                }
            },
            "readAssignmentTarget": {
                "appliesTo": {
                    "principalTypes": ["User"],
                    "resourceTypes": ["AssignmentTarget"],
                }
            },
        },
    }
}

_TYPE_RE = re.compile(
    r"(?<!:)\b(User|Client|ProjectCollection|ProjectRecord|UnassignedQueue|"
    r"ProjectAssignmentRule|ProjectChecklistTemplate|MyFollowUps|GroupQueue|"
    r"GroupTarget|AssignmentTarget)\b"
)


def _build_cedar_engine() -> tuple[Any, Any]:
    from cedarpy import PolicySet, Schema

    text = _TYPE_RE.sub(r"GalaxyIdentity::\1", _DEPLOYED_POLICY_TEXT)
    policy_set = PolicySet.from_str(text)
    schema = Schema.from_json_str(json.dumps(_CEDAR_SCHEMA))
    return policy_set, schema


def _entities_handle(
    schema: Any, inline_user: dict[str, Any] | list[dict[str, Any]] | None
) -> Any:
    from cedarpy import Entities

    def _flatten(value: Any) -> Any:
        if isinstance(value, dict):
            if "set" in value:
                return [_flatten(item) for item in value["set"]]
            if "string" in value:
                return value["string"]
            if "long" in value:
                return value["long"]
            if "boolean" in value:
                return value["boolean"]
        return value

    raw: list[dict[str, Any]] = []
    if inline_user is not None:
        entities = inline_user if isinstance(inline_user, list) else [inline_user]
        for entry in entities:
            identifier = entry.get("identifier") or {}
            attrs = entry.get("attributes") or {}
            raw.append(
                {
                    "uid": {
                        "__entity": {
                            "type": "GalaxyIdentity::"
                            + str(identifier.get("entityType", "User")),
                            "id": str(identifier.get("entityId", "")),
                        }
                    },
                    "attrs": {key: _flatten(value) for key, value in attrs.items()},
                    "parents": [],
                }
            )
    return Entities.from_json_str(json.dumps(raw), schema)


def _flatten_context(context: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in context.items():
        if isinstance(value, dict):
            if "set" in value:
                out[key] = [item.get("string") for item in value["set"]]
                continue
            if "string" in value:
                out[key] = value["string"]
                continue
        out[key] = value
    return out


def _decide(
    engine: tuple[Any, Any],
    *,
    principal_type: str = "User",
    principal_id: str = "pm-1",
    roles: tuple[str, ...] = ("customerProjectManager",),
    sub: str | None = None,
    action: str = "manageProjectAssignment",
    resource_type: str = "GroupQueue",
    resource_id: str = "g-1",
    context: dict[str, Any] | None = None,
) -> str:
    from cedarpy import is_authorized

    policy_set, schema = engine
    inline: list[dict[str, Any]] | None = [
        {
            "identifier": {"entityType": "User", "entityId": principal_id},
            "attributes": {
                "roles": {"set": [{"string": role} for role in roles]},
                "sub": {"string": sub if sub is not None else principal_id},
            },
        }
    ]
    entities = _entities_handle(schema, inline if principal_type == "User" else None)
    request = {
        "principal": f'GalaxyIdentity::{principal_type}::"{principal_id}"',
        "action": f'GalaxyIdentity::Action::"{action}"',
        "resource": f'GalaxyIdentity::{resource_type}::"{resource_id}"',
        "context": _flatten_context(context or {}),
    }
    decision = is_authorized(request, policy_set, entities, None).decision
    return str(getattr(decision, "name", decision))


@pytest.fixture(scope="module")
def cedar() -> tuple[Any, Any]:
    return _build_cedar_engine()


# ---------------------------------------------------------------------------
# A1. Policy text, count, principal type, no GroupTarget permit, has-guards
# ---------------------------------------------------------------------------


def _stack_statement(source: str, var_name: str) -> str:
    """Concatenate one stack statement's single-quoted literal parts."""
    match = re.search(rf"const {var_name} =\s*(.+?);", source, re.S)
    assert match is not None, f"statement variable {var_name} not found"
    parts = re.findall(r"'([^']*)'", match.group(1))
    assert parts, f"statement {var_name} has no literal parts"
    return "".join(parts)


def test_cedar_policy_text_matches_the_stacks_and_counts() -> None:
    """Task 9.3 / design › Security and IAM › policy counts: the project-
    management stack declares 20 policies (15 delivered + 5 new); the five
    new names are present and each statement starts ``permit(principal is
    User, action ==``; no new (or any mirrored) permit text names
    ``GroupTarget``; the two ``has``-guards and the 15 mirrored statements
    still exist in the stacks."""
    identity = (ROOT / "infra" / "lib" / "identity-stack.ts").read_text()
    pm = (ROOT / "infra" / "lib" / "project-management-stack.ts").read_text()

    # Policy count from the cedarPolicies map: 20 entries (5 new).
    block = re.search(
        r"const cedarPolicies: Record<string, string> = \{(.+?)\n    \};", pm, re.S
    )
    assert block is not None, "cedarPolicies map not found in the stack"
    names = re.findall(r"^\s{6}(\w+):", block.group(1), re.M)
    assert len(names) == 20, f"expected 20 policies, got {len(names)}: {names}"
    for new_name in (
        "ProjectManagementGroupQueueAssign",
        "ProjectManagementGroupQueueClaim",
        "ProjectManagementGroupQueueReadGroup",
        "ProjectManagementGroupQueueReadCollection",
        "ProjectManagementReadAssignmentTarget",
    ):
        assert new_name in names, f"missing new policy {new_name}"

    # Each new statement starts with `permit(principal is User, action ==`.
    for var in (
        "groupQueueAssignStatement",
        "groupQueueClaimStatement",
        "groupQueueReadGroupStatement",
        "groupQueueReadCollectionStatement",
        "readAssignmentTargetStatement",
    ):
        statement = _stack_statement(pm, var)
        assert statement.startswith("permit(principal is User, action =="), (
            f"{var} must carry principal is User: {statement!r}"
        )
        assert "GroupTarget" not in statement, f"{var} must not name GroupTarget"

    # The two `has`-guards on the delivered permits stay in the stack.
    assert "resource is ProjectRecord && context has targetOwner" in pm
    assert "&& context has targetUserId " in pm
    assert "project-management" in pm

    # The identity-stack admin blanket and the five additive statements in the
    # mirrored text drift-guard: the fragments must still be in the stacks.
    assert 'permit(principal, action, resource) when { principal is User && ' in identity
    assert "readAssignmentTarget: {" in identity
    assert "GroupQueue: entityType()" in identity
    assert "GroupTarget: entityType()" in identity
    assert "AssignmentTarget: entityType()" in identity
    assert "context has targetOwner" in pm
    assert "context has targetUserId" in pm
    assert "!(context has targetUserGroups)" in pm
    assert "!context.administeredGroups.isEmpty()" in pm
    assert "`GroupTarget` appears in NO policy" in pm  # documented design note

    # No mirrored permit text names GroupTarget as a resource.
    assert "resource is GroupTarget" not in _DEPLOYED_POLICY_TEXT
    permits = [stmt for stmt in _DEPLOYED_POLICY_TEXT.split("permit(") if stmt.strip()]
    assert len(permits) == 16, f"mirror has {len(permits)} permits (11 delivered + 5 new)"


def test_policy__group_queue_claim_and_assign_matrix(cedar: tuple[Any, Any]) -> None:
    """The five additive GroupQueue / AssignmentTarget / GroupTarget permits:
    a member claims ALLOW; a non-member covering PM and a non-member group
    admin deny; the claim call omitting targetUserGroups cannot match the
    assign permit (m-5834) and a plain member's assign/transfer (which
    carries targetUserGroups) cannot match the claim permit; a group admin
    assigns a member ALLOW and denies a non-member, outside their groups or on
    a person-owned project; GroupTarget denies for PGM and group admin and
    allows only the admin blanket."""
    g1 = "g-1"
    g2 = "g-2"

    # Claim: memberGroups contains targetGroup, no targetUserGroups.
    assert _decide(
        cedar,
        action="manageProjectAssignment",
        resource_type="GroupQueue",
        context={
            "targetGroup": {"string": g1},
            "memberGroups": {"set": [{"string": g1}]},
            "targetCustomer": {"string": "c-1"},
        },
    ) == "Allow"
    # Non-member covering PM: empty memberGroups present.
    assert _decide(
        cedar,
        action="manageProjectAssignment",
        resource_type="GroupQueue",
        context={
            "targetGroup": {"string": g1},
            "memberGroups": {"set": []},
            "targetCustomer": {"string": "c-1"},
        },
    ) == "Deny"
    # Non-member group admin claiming: memberGroups empty, no targetUserGroups.
    assert _decide(
        cedar,
        action="manageProjectAssignment",
        resource_type="GroupQueue",
        context={
            "targetGroup": {"string": g1},
            "memberGroups": {"set": []},
            "administeredGroups": {"set": [{"string": g1}]},
            "targetCustomer": {"string": "c-1"},
        },
    ) == "Deny"
    # Claim call omitting targetUserGroups cannot match the assignment permit
    # even when the caller administers the group.
    assert _decide(
        cedar,
        action="manageProjectAssignment",
        resource_type="GroupQueue",
        context={
            "targetGroup": {"string": g1},
            "administeredGroups": {"set": [{"string": g1}]},
            "memberGroups": {"set": []},
            "targetCustomer": {"string": "c-1"},
        },
    ) == "Deny"

    # Group admin assign to a member: administeredGroups and targetUserGroups
    # both contain the owning group.
    assert _decide(
        cedar,
        action="manageProjectAssignment",
        resource_type="GroupQueue",
        context={
            "targetGroup": {"string": g1},
            "administeredGroups": {"set": [{"string": g1}]},
            "targetUserGroups": {"set": [{"string": g1}]},
            "memberGroups": {"set": []},
            "targetCustomer": {"string": "c-1"},
        },
    ) == "Allow"
    # Non-member target: targetUserGroups lacks the group.
    assert _decide(
        cedar,
        action="manageProjectAssignment",
        resource_type="GroupQueue",
        context={
            "targetGroup": {"string": g1},
            "administeredGroups": {"set": [{"string": g1}]},
            "targetUserGroups": {"set": []},
            "memberGroups": {"set": []},
            "targetCustomer": {"string": "c-1"},
        },
    ) == "Deny"
    # Group admin outside their groups.
    assert _decide(
        cedar,
        action="manageProjectAssignment",
        resource_type="GroupQueue",
        context={
            "targetGroup": {"string": g2},
            "administeredGroups": {"set": [{"string": g1}]},
            "targetUserGroups": {"set": [{"string": g1}]},
            "memberGroups": {"set": []},
            "targetCustomer": {"string": "c-1"},
        },
    ) == "Deny"
    # Plain member (not a group admin) assign/transfer: targetUserGroups
    # present blocks the claim permit and administeredGroups is empty
    # (m-5834) → deny.
    assert _decide(
        cedar,
        action="manageProjectAssignment",
        resource_type="GroupQueue",
        context={
            "targetGroup": {"string": g1},
            "administeredGroups": {"set": []},
            "targetUserGroups": {"set": [{"string": g1}]},
            "memberGroups": {"set": [{"string": g1}]},
            "targetCustomer": {"string": "c-1"},
        },
    ) == "Deny"

    # Group admin on a person-owned project: the loaded row decides on
    # ProjectRecord with targetOwner = the owner; not the owner, not PGM.
    assert _decide(
        cedar,
        action="manageProjectAssignment",
        resource_type="ProjectRecord",
        resource_id="p-1",
        roles=("customerProjectManager",),
        principal_id="group-admin",
        context={
            "targetOwner": {"string": "pm-1"},
            "assignedCustomers": {"set": [{"string": "c-1"}]},
            "targetCustomer": {"string": "c-1"},
        },
    ) == "Deny"

    # GroupTarget: no permit — PGM and group admin deny, admin allows.
    assert _decide(
        cedar,
        action="manageProjectAssignment",
        resource_type="GroupTarget",
        resource_id="p-1",
        roles=("programManager",),
        principal_id="pgm-1",
        context={"targetCustomer": {"string": "c-1"}},
    ) == "Deny"
    assert _decide(
        cedar,
        action="manageProjectAssignment",
        resource_type="GroupTarget",
        resource_id="p-1",
        roles=("customerProjectManager",),
        principal_id="group-admin",
        context={"targetCustomer": {"string": "c-1"}},
    ) == "Deny"
    assert _decide(
        cedar,
        action="manageProjectAssignment",
        resource_type="GroupTarget",
        resource_id="p-1",
        roles=("admin",),
        principal_id="admin-1",
        context={"targetCustomer": {"string": "c-1"}},
    ) == "Allow"


def test_policy__group_queue_read_and_assignment_target_matrix(
    cedar: tuple[Any, Any],
) -> None:
    """Group-queue reads: a member reads the named queue and the collection
    (named-group permit and the ``!isEmpty()`` collection permit); a group
    admin reads the named queue and the collection through
    administeredGroups; an outsider with empty sets denies both; the owning
    group's admin reads ``AssignmentTarget`` and a member denies."""
    g1 = "g-1"
    # Member named read.
    assert _decide(
        cedar,
        action="readProjectData",
        resource_type="GroupQueue",
        context={
            "targetGroup": {"string": g1},
            "administeredGroups": {"set": []},
            "memberGroups": {"set": [{"string": g1}]},
        },
    ) == "Allow"
    # Member collection read (memberGroups non-empty).
    assert _decide(
        cedar,
        action="readProjectData",
        resource_type="GroupQueue",
        context={
            "administeredGroups": {"set": []},
            "memberGroups": {"set": [{"string": g1}]},
        },
    ) == "Allow"
    # Group admin named read.
    assert _decide(
        cedar,
        action="readProjectData",
        resource_type="GroupQueue",
        context={
            "targetGroup": {"string": g1},
            "administeredGroups": {"set": [{"string": g1}]},
            "memberGroups": {"set": []},
        },
    ) == "Allow"
    # Group admin collection read.
    assert _decide(
        cedar,
        action="readProjectData",
        resource_type="GroupQueue",
        context={
            "administeredGroups": {"set": [{"string": g1}]},
            "memberGroups": {"set": []},
        },
    ) == "Allow"
    # Outsider named read: both sets present but empty.
    assert _decide(
        cedar,
        action="readProjectData",
        resource_type="GroupQueue",
        context={
            "targetGroup": {"string": g1},
            "administeredGroups": {"set": []},
            "memberGroups": {"set": []},
        },
    ) == "Deny"
    # Outsider collection read: both empty sets (collection permit !isEmpty).
    assert _decide(
        cedar,
        action="readProjectData",
        resource_type="GroupQueue",
        context={
            "administeredGroups": {"set": []},
            "memberGroups": {"set": []},
        },
    ) == "Deny"
    # Outsider named read for another group with membership in g-1.
    assert _decide(
        cedar,
        action="readProjectData",
        resource_type="GroupQueue",
        context={
            "targetGroup": {"string": "g-2"},
            "administeredGroups": {"set": []},
            "memberGroups": {"set": [{"string": g1}]},
        },
    ) == "Deny"

    # readAssignmentTarget on AssignmentTarget: the owning group's admin
    # allows; a member denies.
    assert _decide(
        cedar,
        action="readAssignmentTarget",
        resource_type="AssignmentTarget",
        resource_id="p-1",
        context={
            "targetGroup": {"string": g1},
            "administeredGroups": {"set": [{"string": g1}]},
            "memberGroups": {"set": [{"string": g1}]},
        },
    ) == "Allow"
    assert _decide(
        cedar,
        action="readAssignmentTarget",
        resource_type="AssignmentTarget",
        resource_id="p-1",
        context={
            "targetGroup": {"string": g1},
            "administeredGroups": {"set": []},
            "memberGroups": {"set": [{"string": g1}]},
        },
    ) == "Deny"
    # Admin blanket allows every new decision.
    for action, resource_type in (
        ("manageProjectAssignment", "GroupTarget"),
        ("manageProjectAssignment", "GroupQueue"),
        ("readProjectData", "GroupQueue"),
        ("readAssignmentTarget", "AssignmentTarget"),
    ):
        assert _decide(
            cedar,
            action=action,
            resource_type=resource_type,
            roles=("admin",),
            principal_id="admin-1",
            context={"targetCustomer": {"string": "c-1"}},
        ) == "Allow"


def test_policy__has_guards_rule_scope_and_deny_by_absence(cedar: tuple[Any, Any]) -> None:
    """The two ``has``-guards and the deny-by-absence invariant: an omitted
    ``targetOwner`` on ProjectRecord denies (no evaluation error); a PGM
    group-target rule (no ``targetUserId``) denies while an in-scope person
    rule allows; ``internalReadOnly`` denies every mutation and the group
    queue; an M2M Client denies every new decision; a program-manager
    non-member cannot claim from a group queue."""
    # ProjectRecord without targetOwner: matched by no permit → Deny.
    assert _decide(
        cedar,
        action="manageProjectAssignment",
        resource_type="ProjectRecord",
        resource_id="task-1",
        roles=("customerProjectManager",),
        principal_id="pm-1",
        context={
            "assignedCustomers": {"set": [{"string": "c-1"}]},
            "targetCustomer": {"string": "c-1"},
        },
    ) == "Deny"
    # With targetOwner = caller and coverage → Allow (positive control).
    assert _decide(
        cedar,
        action="manageProjectAssignment",
        resource_type="ProjectRecord",
        resource_id="p-1",
        roles=("customerProjectManager",),
        principal_id="pm-1",
        context={
            "targetOwner": {"string": "pm-1"},
            "assignedCustomers": {"set": [{"string": "c-1"}]},
            "targetCustomer": {"string": "c-1"},
        },
    ) == "Allow"

    # PGM group-target rule: no targetUserId key → rule-scope permit fails and
    # the read permit fails on `has targetCustomer`.
    assert _decide(
        cedar,
        action="manageProjectAssignment",
        resource_type="ProjectAssignmentRule",
        resource_id="rule-1",
        roles=("programManager",),
        principal_id="pgm-1",
        context={
            "targetCustomer": {"string": "c-1"},
            "assignedCustomers": {"set": [{"string": "c-1"}]},
            "supervisedPMs": {"set": [{"string": "pm-1"}]},
        },
    ) == "Deny"
    # PGM in-scope person rule (targetUserId present and supervised) → Allow.
    assert _decide(
        cedar,
        action="manageProjectAssignment",
        resource_type="ProjectAssignmentRule",
        resource_id="rule-1",
        roles=("programManager",),
        principal_id="pgm-1",
        context={
            "targetCustomer": {"string": "c-1"},
            "targetUserId": {"string": "pm-1"},
            "assignedCustomers": {"set": [{"string": "c-1"}]},
            "supervisedPMs": {"set": [{"string": "pm-1"}]},
        },
    ) == "Allow"
    # Admin group-target rule: admin blanket.
    assert _decide(
        cedar,
        action="manageProjectAssignment",
        resource_type="ProjectAssignmentRule",
        resource_id="rule-1",
        roles=("admin",),
        principal_id="admin-1",
        context={
            "targetCustomer": {"string": "c-1"},
            "assignedCustomers": {"set": [{"string": "c-1"}]},
        },
    ) == "Allow"

    # internalReadOnly: denied on every mutation and on the group queue.
    for action, resource_type in (
        ("manageProjectAssignment", "ProjectRecord"),
        ("manageProjectAssignment", "UnassignedQueue"),
        ("manageProjectAssignment", "GroupQueue"),
        ("manageProjectAssignment", "GroupTarget"),
        ("manageProjectAssignment", "ProjectAssignmentRule"),
        ("manageProjectData", "ProjectRecord"),
        ("readProjectData", "GroupQueue"),
        ("readAssignmentTarget", "AssignmentTarget"),
    ):
        assert _decide(
            cedar,
            action=action,
            resource_type=resource_type,
            roles=("internalReadOnly",),
            principal_id="ro-1",
            context={
                "targetGroup": {"string": "g-1"},
                "administeredGroups": {"set": []},
                "memberGroups": {"set": []},
                "targetCustomer": {"string": "c-1"},
                "assignedCustomers": {"set": []},
            },
        ) == "Deny", f"internalReadOnly must deny {action} on {resource_type}"

    # M2M Client: denied on every new route/permit.
    for action, resource_type in (
        ("manageProjectAssignment", "GroupQueue"),
        ("manageProjectAssignment", "GroupTarget"),
        ("readProjectData", "GroupQueue"),
        ("readAssignmentTarget", "AssignmentTarget"),
        ("manageProjectAssignment", "ProjectRecord"),
    ):
        assert _decide(
            cedar,
            principal_type="Client",
            principal_id="client-project-management-m2m",
            action=action,
            resource_type=resource_type,
            context={
                "targetGroup": {"string": "g-1"},
                "administeredGroups": {"set": [{"string": "g-1"}]},
                "memberGroups": {"set": [{"string": "g-1"}]},
                "targetUserGroups": {"set": [{"string": "g-1"}]},
                "targetCustomer": {"string": "c-1"},
            },
        ) == "Deny", f"Client must deny {action} on {resource_type}"

    # PGM non-member cannot claim from a group queue.
    assert _decide(
        cedar,
        action="manageProjectAssignment",
        resource_type="GroupQueue",
        roles=("programManager",),
        principal_id="pgm-1",
        context={
            "targetGroup": {"string": "g-1"},
            "memberGroups": {"set": []},
            "targetCustomer": {"string": "c-1"},
        },
    ) == "Deny"


# ===========================================================================
# B. Router decisions with real Cedar (through the real policy helper)
# ===========================================================================


class RealCedarPolicyClient:
    """A ``PolicyClient`` adapter that answers every VP ``IsAuthorized`` call
    with the real Cedar engine over the deployed policy text."""

    def __init__(self) -> None:
        self._policy_set, self._schema = _build_cedar_engine()
        self.calls: list[dict[str, Any]] = []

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
        from cedarpy import is_authorized

        self.calls.append(
            {
                "principal": principal,
                "action": action,
                "resource": resource,
                "context": context,
                "entities": entities,
            }
        )
        entity_handle = _entities_handle(self._schema, entities)
        request = {
            "principal": (
                f"GalaxyIdentity::{principal.get('entityType')}::"
                f'"{principal.get("entityId")}"'
            ),
            "action": f'GalaxyIdentity::Action::"{action.get("actionId")}"',
            "resource": (
                f"GalaxyIdentity::{resource.get('entityType')}::"
                f'"{resource.get("entityId")}"'
            ),
            "context": _flatten_context(context),
        }
        result = is_authorized(request, self._policy_set, entity_handle, None)
        decision = str(getattr(result.decision, "name", result.decision))
        return IsAuthorizedResult(
            decision="ALLOW" if decision == "Allow" else "IMPLICIT_DENY"
        )


class _RaisingPolicyClient:
    """A policy client that always raises (VP outage → 503 fail closed)."""

    def is_authorized(self, **_kwargs: Any) -> IsAuthorizedResult:
        raise RuntimeError("VP timeout")


#: The identity-access harness's idempotency table (also created by this
#: module's moto fixture for the deletion-guard leg; see
#: ``_identity_idempotency_env``).
IDENTITY_IDEMPOTENCY_TABLE = "galaxy-idempotency-contract"


def _clear_idempotency_tables() -> None:
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    for table in (IDEMPOTENCY_TABLE, IDENTITY_IDEMPOTENCY_TABLE):
        desc = client.describe_table(TableName=table)["Table"]
        key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
        start_key: dict | None = None
        while True:
            resp = client.scan(
                TableName=table,
                **({"ExclusiveStartKey": start_key} if start_key else {}),
            )
            for item in resp.get("Items", []):
                client.delete_item(
                    TableName=table, Key={a: item[a] for a in key_attrs}
                )
            start_key = resp.get("LastEvaluatedKey")
            if not start_key:
                break


@contextlib.contextmanager
def _identity_idempotency_env() -> Iterator[None]:
    """Point ``IDEMPOTENCY_TABLE_NAME`` at the identity-access table while the
    deletion-guard leg drives the identity-access handler.

    The identity-access handler's shared ``IdempotencyGateway`` caches its
    persistence layer on first use process-wide; under this module's
    project-management env it would bind to ``galaxy-idempotency-pm-contract``
    and leave ``tests/security/test_user_groups.py`` (whose moto mock creates
    only ``galaxy-idempotency-contract``) hitting a missing table (F-1,
    m-6066). The identity-access table is created in this module's moto fixture
    too, so the guard leg still runs against a real table and the handler's
    cached binding matches the other identity-access modules afterwards.
    """
    previous = os.environ.get("IDEMPOTENCY_TABLE_NAME")
    os.environ["IDEMPOTENCY_TABLE_NAME"] = IDENTITY_IDEMPOTENCY_TABLE
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("IDEMPOTENCY_TABLE_NAME", None)
        else:
            os.environ["IDEMPOTENCY_TABLE_NAME"] = previous


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_tables() -> Iterator[None]:
    import boto3
    from moto import mock_aws

    # Hold IDEMPOTENCY_TABLE_NAME on the project-management table for this
    # module (like every other module driving the harness): the shared
    # IdempotencyGateway caches its persistence layer on first use, so
    # binding it while another harness's env value is active (identity_wsgi's
    # ``galaxy-idempotency-contract``, set at its import) would point the
    # gateway at a table the next module's moto mock does not create. The
    # identity-access leg of the deletion-guard test overrides the env to its
    # own table (``_identity_idempotency_env``), which is created here too.
    with idempotency_table_env(), mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-2")
        for table in (IDEMPOTENCY_TABLE, IDENTITY_IDEMPOTENCY_TABLE):
            client.create_table(
                TableName=table,
                KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST",
            )
        yield


@pytest.fixture(autouse=True)
def _real_cedar_router() -> Iterator[RealCedarPolicyClient]:
    """Fresh harness + real Cedar policy client + empty idempotency tables."""
    reset_harness()
    client = RealCedarPolicyClient()
    deps.set_vp_client(client)
    _clear_idempotency_tables()
    with caller_injection():
        yield client


def _idem(key: str) -> dict[str, str]:
    return {"Idempotency-Key": key}


def _assert_error(result: Any, status: int, reason: str | None = None) -> None:
    assert result.status == status, (
        f"expected {status}, got {result.status}: {result.body}"
    )
    assert isinstance(result.body, dict)
    assert set(result.body) <= _TMF_ERROR_KEYS, result.body
    assert result.body.get("code") and result.body.get("reason")
    if reason is not None:
        assert result.body["reason"] == reason
    assert result.headers.get("x-correlation-id")


def _g1(
    *,
    admins: tuple[str, ...] = (GROUP_ADMIN_SUB,),
    members: tuple[str, ...] = (GROUP_MEMBER_SUB,),
    covers: tuple[str, ...] = (CUSTOMER_A,),
) -> uuid.UUID:
    return seed_group(
        GROUP_G1_NAME,
        group_id=GROUP_G1_ID,
        admins=list(admins),
        members=list(members),
        covered_customers=list(covers),
    )


def _assignment_events() -> list[dict[str, Any]]:
    return [
        envelope
        for envelope in published_envelopes()
        if envelope.get("type", "").endswith(".CustomerProjectAssignmentChangeEvent")
    ]


def _task_events() -> list[dict[str, Any]]:
    return [
        envelope
        for envelope in published_envelopes()
        if envelope.get("type", "").endswith(".ProjectTaskAssignmentChangeEvent")
    ]


def _project(project_id: uuid.UUID | str) -> dict[str, Any]:
    for row in dsql().tables["project_customer_project"]:
        if str(row["id"]) == str(project_id):
            return row
    raise AssertionError(f"project {project_id} not found")


def _owner_group(project_id: uuid.UUID | str) -> str | None:
    value = _project(project_id).get("owner_group_id")
    return str(value) if value is not None else None


def _owner_user(project_id: uuid.UUID | str) -> str | None:
    value = _project(project_id).get("owner_user_id")
    return str(value) if value is not None else None


def _seed_task(
    task_id: uuid.UUID | str, project_id: uuid.UUID | str, *, owner: str | None = None
) -> None:
    seed_rows(
        "project_task",
        [
            {
                "id": task_id,
                "customer_project_id": project_id,
                "site_id": None,
                "title": "Task",
                "description": None,
                "owner": owner,
                "status": "open",
                "due_date": DUE_TS,
                "transitions": [],
                "created_by": ADMIN_CALLER.subject,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            }
        ],
    )


def _history(project_id: uuid.UUID | str) -> list[dict[str, Any]]:
    return [
        row
        for row in table_rows("project_assignment_history")
        if str(row.get("customer_project_id")) == str(project_id)
    ]


# ---------------------------------------------------------------------------
# B1. Claim of a group-owned row (ISS-1 / ADV-1 / ADV-7)
# ---------------------------------------------------------------------------


def test_router__claim_group_owned_member_allows_and_non_member_covering_pm_denies(
    _real_cedar_router: RealCedarPolicyClient,
) -> None:
    """Spec 'A project manager claims a project waiting in their group's
    queue' and 'Projects are claimed, assigned and transferred through
    authorized modes' (ISS-1 / ADV-1 / ADV-7): a member claim ALLOWs 200 with
    the group owner cleared; a non-member covering PM and a non-member group
    admin deny 403 with the failing-condition message that does not contain
    the group's name or id — owner unchanged, no history row, no outbox row,
    no event."""
    _g1()
    project_id = seed_group_project(GROUP_G1_ID, customer=CUSTOMER_A, name="Queued")

    # Non-member covering PM (pm-contract-sub covers c-1 directly).
    set_caller(PM_CALLER)
    refused = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{project_id}/claim",
        headers=_idem("sec-claim-nonmember"),
    )
    _assert_error(refused, 403, "Forbidden")
    assert refused.body["message"] == (
        f"Caller is not a member of the user group that owns project '{project_id}'"
    )
    assert GROUP_G1_NAME not in str(refused.body)
    assert str(GROUP_G1_ID) not in str(refused.body)
    assert _owner_group(project_id) == str(GROUP_G1_ID)
    assert _owner_user(project_id) is None
    assert _history(project_id) == []
    assert table_rows("project_outbox") == []
    assert _assignment_events() == []

    # Non-member group admin claiming: also denied.
    set_caller(GROUP_ADMIN_CALLER)
    admin_refused = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{project_id}/claim",
        headers=_idem("sec-claim-nonmember-admin"),
    )
    _assert_error(admin_refused, 403, "Forbidden")
    assert GROUP_G1_NAME not in str(admin_refused.body)
    assert _owner_group(project_id) == str(GROUP_G1_ID)
    assert _history(project_id) == []

    # A member claims: 200, group cleared, member owner.
    set_caller(GROUP_MEMBER_CALLER)
    claimed = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{project_id}/claim",
        headers=_idem("sec-claim-member"),
    )
    assert claimed.status == 200, claimed.body
    assert claimed.body["ownerUserId"] == GROUP_MEMBER_SUB
    assert claimed.body.get("ownerGroupId") is None
    assert claimed.body["ownerDisplayName"] == "group-member@example.com"
    assert _owner_group(project_id) is None
    assert _owner_user(project_id) == GROUP_MEMBER_SUB
    assert len(_history(project_id)) == 1
    assert _history(project_id)[0]["mode"] == "claim"
    assert len(_assignment_events()) == 1

    # An unassigned claim stays the delivered UnassignedQueue role decision:
    # a covering PM claims PROJ_A (200).
    set_caller(PM_CALLER)
    unassigned_claim = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/claim",
        headers=_idem("sec-claim-unassigned"),
    )
    assert unassigned_claim.status == 200, unassigned_claim.body
    assert unassigned_claim.body["ownerUserId"] == PM_CALLER.subject

    # A claim on a person-owned project is 409 AlreadyClaimed (delivered role
    # decision, conditional update loses).
    set_caller(PM_SECOND_CALLER)
    owned_claim = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/claim",
        headers=_idem("sec-claim-owned"),
    )
    _assert_error(owned_claim, 409, "AlreadyClaimed")
    assert _owner_user(PROJ_A_ID) == PM_CALLER.subject


# ---------------------------------------------------------------------------
# B2. Claim/assignment permit separation (m-5834)
# ---------------------------------------------------------------------------


def test_router__plain_member_assign_or_transfer_group_owned_is_403_generic(
    _real_cedar_router: RealCedarPolicyClient,
) -> None:
    """m-5834: a plain member (not a group admin) of the owning group cannot
    satisfy the claim permit with an assign/transfer call (targetUserGroups
    present) and has no administeredGroups — both assign and transfer are 403
    with the generic message, owner unchanged, no history/outbox/event; the
    member's claim still ALLOWs and the group admin's assign still ALLOWs."""
    _g1()
    p_assign = seed_group_project(GROUP_G1_ID, customer=CUSTOMER_A, name="A")
    p_transfer = seed_group_project(GROUP_G1_ID, customer=CUSTOMER_A, name="B")
    p_claim = seed_group_project(GROUP_G1_ID, customer=CUSTOMER_A, name="C")
    p_gadmin = seed_group_project(GROUP_G1_ID, customer=CUSTOMER_A, name="D")

    set_caller(GROUP_MEMBER_CALLER)
    denied = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{p_assign}/assign",
        headers=_idem("sec-member-assign"),
        json_body={"targetOwner": GROUP_MEMBER_SUB},
    )
    _assert_error(denied, 403, "Forbidden")
    assert denied.body["message"] == "Access denied by policy"
    assert GROUP_G1_NAME not in str(denied.body)
    assert _owner_group(p_assign) == str(GROUP_G1_ID)
    assert _history(p_assign) == []
    assert table_rows("project_outbox") == []
    assert _assignment_events() == []

    transferred = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{p_transfer}/transfer",
        headers=_idem("sec-member-transfer"),
        json_body={"targetOwner": GROUP_MEMBER_SUB},
    )
    _assert_error(transferred, 403, "Forbidden")
    assert transferred.body["message"] == "Access denied by policy"
    assert _owner_group(p_transfer) == str(GROUP_G1_ID)
    assert _history(p_transfer) == []
    assert _assignment_events() == []

    # The member's claim still ALLOWs.
    claimed = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{p_claim}/claim",
        headers=_idem("sec-member-claim"),
    )
    assert claimed.status == 200, claimed.body
    assert claimed.body["ownerUserId"] == GROUP_MEMBER_SUB

    # The group admin's assign still ALLOWs.
    set_caller(GROUP_ADMIN_CALLER)
    assigned = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{p_gadmin}/assign",
        headers=_idem("sec-gadmin-assign"),
        json_body={"targetOwner": GROUP_MEMBER_SUB},
    )
    assert assigned.status == 200, assigned.body
    assert assigned.body["ownerUserId"] == GROUP_MEMBER_SUB
    assert assigned.body.get("ownerGroupId") is None


# ---------------------------------------------------------------------------
# B3. Group admin assignment matrix + removals
# ---------------------------------------------------------------------------


def test_router__group_admin_assign_matrix_and_removed_authority(
    _real_cedar_router: RealCedarPolicyClient,
) -> None:
    """Spec 'Group admins assign their groups' projects to group members' and
    'Assignment refusals name the failing condition': a group admin assigns an
    eligible member (200); a non-member target is 403 naming target and group;
    a project in another group's queue is 403 naming the condition; a
    person-owned project is 403; an ineligible member is 400; a removed group
    admin is 403 on the next request; a removed member is refused; every
    refusal leaves ownership unchanged and publishes nothing."""
    _g1(members=(GROUP_MEMBER_SUB,))
    seed_group(
        GROUP_G2_NAME,
        group_id=GROUP_G2_ID,
        admins=["group-admin-two"],
        members=["group-member-two"],
        covered_customers=(CUSTOMER_B,),
    )
    seed_directory_user(
        "member-nonpm", email="member-nonpm@example.com", roles=(), covers=()
    )
    seed_group(GROUP_G1_NAME, group_id=GROUP_G1_ID, members=["member-nonpm"])

    p_ok = seed_group_project(GROUP_G1_ID, customer=CUSTOMER_A, name="OK")
    p_nonmember = seed_group_project(GROUP_G1_ID, customer=CUSTOMER_A, name="NonMember")
    p_outside = seed_group_project(GROUP_G2_ID, customer=CUSTOMER_B, name="Outside")
    p_person = seed_project(
        uuid.uuid4(), customer=CUSTOMER_A, name="PersonOwned", owner_user_id=PM_CALLER.subject
    )
    p_ineligible = seed_group_project(GROUP_G1_ID, customer=CUSTOMER_A, name="Ineligible")
    p_revoked = seed_group_project(GROUP_G1_ID, customer=CUSTOMER_A, name="Revoked")
    p_member_revoked = seed_group_project(GROUP_G1_ID, customer=CUSTOMER_A, name="MemberRevoked")

    set_caller(GROUP_ADMIN_CALLER)

    # Non-member target (pm-second covers c-1 directly but is in no group).
    nonmember = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{p_nonmember}/assign",
        headers=_idem("sec-gadmin-nonmember"),
        json_body={"targetOwner": PM_SECOND_SUB},
    )
    _assert_error(nonmember, 403, "Forbidden")
    assert nonmember.body["message"] == (
        f"User '{PM_SECOND_SUB}' is not a member of user group '{GROUP_G1_NAME}'"
    )
    assert _owner_group(p_nonmember) == str(GROUP_G1_ID)

    # Outside the caller's groups.
    outside = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{p_outside}/assign",
        headers=_idem("sec-gadmin-outside"),
        json_body={"targetOwner": "group-member-two"},
    )
    _assert_error(outside, 403, "Forbidden")
    assert outside.body["message"] == (
        f"Project '{p_outside}' is not in the queue of a user group "
        f"'{GROUP_ADMIN_SUB}' administers"
    )
    assert _owner_group(p_outside) == str(GROUP_G2_ID)

    # Person-owned project: ProjectRecord permit denies (targetOwner is the
    # owner, not the caller); the handler's group-scoped message names it.
    person_owned = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{p_person}/assign",
        headers=_idem("sec-gadmin-person"),
        json_body={"targetOwner": GROUP_MEMBER_SUB},
    )
    _assert_error(person_owned, 403, "Forbidden")
    assert person_owned.body["message"] == (
        f"Project '{p_person}' is owned by a person, not by a user group "
        f"'{GROUP_ADMIN_SUB}' administers"
    )
    assert _owner_user(p_person) == PM_CALLER.subject

    # Ineligible member (member, active, but not a project manager) → 400.
    ineligible = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{p_ineligible}/assign",
        headers=_idem("sec-gadmin-ineligible"),
        json_body={"targetOwner": "member-nonpm"},
    )
    _assert_error(ineligible, 400, "InvalidTarget")
    assert "does not hold the project-manager role" in ineligible.body["message"]
    assert _owner_group(p_ineligible) == str(GROUP_G1_ID)

    assert _history(p_nonmember) == []
    assert _history(p_outside) == []
    assert _history(p_person) == []
    assert _history(p_ineligible) == []
    assert _assignment_events() == []

    # Removed group admin: 403 on the next request, no change.
    dsql().tables["identity_user_group_admin"] = [
        row
        for row in dsql().tables["identity_user_group_admin"]
        if not (
            str(row.get("group_id")) == str(GROUP_G1_ID)
            and row.get("user_id") == GROUP_ADMIN_SUB
        )
    ]
    revoked_admin = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{p_revoked}/assign",
        headers=_idem("sec-gadmin-revoked"),
        json_body={"targetOwner": GROUP_MEMBER_SUB},
    )
    _assert_error(revoked_admin, 403, "Forbidden")
    assert _owner_group(p_revoked) == str(GROUP_G1_ID)

    # Removed member: refused (the membership resolution sees no group).
    from project_management_wsgi import remove_group_member

    remove_group_member(str(GROUP_G1_ID), GROUP_MEMBER_SUB)
    set_caller(GROUP_MEMBER_CALLER)
    revoked_member = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{p_member_revoked}/claim",
        headers=_idem("sec-member-revoked"),
    )
    _assert_error(revoked_member, 403, "Forbidden")
    assert _owner_group(p_member_revoked) == str(GROUP_G1_ID)

    # The healthy path: a group admin assigns an eligible member (restore the
    # admin and membership rows first; re-install the real Cedar client and
    # the real harness after the reset).
    reset_harness()
    deps.set_vp_client(_real_cedar_router)
    _g1()
    p_final = seed_group_project(GROUP_G1_ID, customer=CUSTOMER_A, name="Final")
    set_caller(GROUP_ADMIN_CALLER)
    ok = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{p_final}/assign",
        headers=_idem("sec-gadmin-ok"),
        json_body={"targetOwner": GROUP_MEMBER_SUB},
    )
    assert ok.status == 200, ok.body
    assert ok.body["ownerUserId"] == GROUP_MEMBER_SUB
    assert _history(p_final)[0]["actor_user_id"] == GROUP_ADMIN_SUB
    assert len(_assignment_events()) == 1


# ---------------------------------------------------------------------------
# B4. Group queue read and no project access
# ---------------------------------------------------------------------------


def test_router__group_queue_read_routes_and_direct_project_read_still_403(
    _real_cedar_router: RealCedarPolicyClient,
) -> None:
    """Spec 'Group queue lists the waiting project to a member', 'Group admin
    reads the queue of the group they administer', 'A caller outside the group
    cannot read its queue' and 'Reading a group's queue does not grant project
    access': a member reads the named queue and the collection (200), a group
    admin reads its queue, an outsider and internalReadOnly get 403 with no
    entries, a named unknown group is the same 403 (no oracle), and the direct
    read of a queued project for a customer the member does not cover stays
    403 with no project data."""
    _g1()
    seed_group(
        GROUP_G2_NAME,
        group_id=GROUP_G2_ID,
        admins=["group-admin-two"],
        members=["group-member-two"],
        covered_customers=(CUSTOMER_B,),
    )
    p_covered = seed_group_project(GROUP_G1_ID, customer=CUSTOMER_A, name="Covered")
    p_uncovered = seed_group_project(GROUP_G1_ID, customer=CUSTOMER_B, name="Uncovered")

    set_caller(GROUP_MEMBER_CALLER)
    named = call("GET", f"{GROUP_QUEUE}?groupId={GROUP_G1_ID}")
    assert named.status == 200, named.body
    assert {entry["id"] for entry in named.body} == {str(p_covered), str(p_uncovered)}
    collection = call("GET", GROUP_QUEUE)
    assert collection.status == 200, collection.body
    assert {entry["id"] for entry in collection.body} == {
        str(p_covered),
        str(p_uncovered),
    }

    # Another group's queue: 403, same body as an unknown group (no oracle).
    other = call("GET", f"{GROUP_QUEUE}?groupId={GROUP_G2_ID}")
    _assert_error(other, 403, "Forbidden")
    assert other.body["message"] == (
        "Caller is not a member or administrator of that user group"
    )
    assert str(p_covered) not in str(other.body)
    unknown = call("GET", f"{GROUP_QUEUE}?groupId={MISSING_UUID}")
    _assert_error(unknown, 403, "Forbidden")
    assert unknown.body == other.body

    # Queue read grants no project access: the member covers c-1 only (via
    # g-1), so the direct read of p_uncovered (customer c-2) is 403 with no
    # project data; the covered project is readable.
    direct_denied = call("GET", f"{CUSTOMER_PROJECTS}/{p_uncovered}")
    _assert_error(direct_denied, 403, "Forbidden")
    assert "Uncovered" not in str(direct_denied.body)
    direct_allowed = call("GET", f"{CUSTOMER_PROJECTS}/{p_covered}")
    assert direct_allowed.status == 200, direct_allowed.body
    assert direct_allowed.body["ownerGroupName"] == GROUP_G1_NAME

    # The group admin of g-1 reads only g-1's queue.
    set_caller(GROUP_ADMIN_CALLER)
    admin_named = call("GET", f"{GROUP_QUEUE}?groupId={GROUP_G1_ID}")
    assert admin_named.status == 200, admin_named.body
    assert {entry["id"] for entry in admin_named.body} == {
        str(p_covered),
        str(p_uncovered),
    }
    admin_collection = call("GET", GROUP_QUEUE)
    assert admin_collection.status == 200, admin_collection.body
    assert {entry["id"] for entry in admin_collection.body} == {
        str(p_covered),
        str(p_uncovered),
    }

    # An outsider (PM in no group) is 403 on named and collection reads.
    set_caller(PM_CALLER)
    outsider_named = call("GET", f"{GROUP_QUEUE}?groupId={GROUP_G1_ID}")
    _assert_error(outsider_named, 403, "Forbidden")
    outsider_collection = call("GET", GROUP_QUEUE)
    _assert_error(outsider_collection, 403, "Forbidden")
    assert outsider_collection.body["message"] == (
        "Caller is not a member or administrator of any user group"
    )

    # internalReadOnly (no group authority) is 403 on the group queue.
    set_caller(INTERNAL_READ_ONLY_CALLER)
    ro = call("GET", GROUP_QUEUE)
    _assert_error(ro, 403, "Forbidden")
    assert str(p_covered) not in str(ro.body)

    # Platform admin reads every group's queue; an unknown named group is an
    # empty page (not a 403).
    set_caller(ADMIN_CALLER)
    admin_all = call("GET", GROUP_QUEUE)
    assert admin_all.status == 200, admin_all.body
    assert {entry["id"] for entry in admin_all.body} == {
        str(p_covered),
        str(p_uncovered),
    }
    admin_unknown = call("GET", f"{GROUP_QUEUE}?groupId={MISSING_UUID}")
    assert admin_unknown.status == 200, admin_unknown.body
    assert admin_unknown.body == []


# ---------------------------------------------------------------------------
# B5. Eligible-target list with real Cedar
# ---------------------------------------------------------------------------


def test_router__assignment_target_allow_deny_and_no_disclosure(
    _real_cedar_router: RealCedarPolicyClient,
) -> None:
    """Spec 'Assignment targets are offered as searchable eligible lists' and
    'A caller who may not assign or transfer is refused the list': the owning
    group admin reads the eligible members via readAssignmentTarget on
    AssignmentTarget (200, display names and group names only — no roles or
    customer assignments); a member is 403; a non-assigner PM is 403 with no
    target data; the admin reads the group list; a non-admin naming kind=group
    is refused; the owning PM of a person-owned project reads its transfer
    list and a non-owner PM is 403."""
    _g1()
    owned = seed_project(
        uuid.uuid4(),
        customer=CUSTOMER_A,
        name="Person owned",
        owner_user_id=PM_CALLER.subject,
    )
    group_project = seed_group_project(
        GROUP_G1_ID, customer=CUSTOMER_A, name="Group owned"
    )

    set_caller(GROUP_ADMIN_CALLER)
    targets = call(
        "GET", f"{ASSIGNMENT_TARGET}?customerProjectId={group_project}"
    )
    assert targets.status == 200, targets.body
    entries = {entry["id"]: entry for entry in targets.body}
    assert GROUP_MEMBER_SUB in entries
    assert PM_CALLER.subject not in entries
    assert entries[GROUP_MEMBER_SUB]["displayName"] == "group-member@example.com"
    assert entries[GROUP_MEMBER_SUB]["userGroups"] == [
        {"id": str(GROUP_G1_ID), "name": GROUP_G1_NAME}
    ]
    for entry in targets.body:
        assert set(entry) <= {"id", "kind", "displayName", "userGroups"}
        assert "roles" not in entry and "customers" not in entry

    # Group admin naming kind=group: GroupTarget has no permit → 403.
    group_list = call(
        "GET", f"{ASSIGNMENT_TARGET}?customerProjectId={group_project}&kind=group"
    )
    _assert_error(group_list, 403, "Forbidden")

    # A member reading the target list: readAssignmentTarget requires
    # administeredGroups → 403 with no target data.
    set_caller(GROUP_MEMBER_CALLER)
    member_read = call(
        "GET", f"{ASSIGNMENT_TARGET}?customerProjectId={group_project}"
    )
    _assert_error(member_read, 403, "Forbidden")
    assert member_read.body["message"] == (
        f"Caller may not assign or transfer project '{group_project}'"
    )
    assert GROUP_MEMBER_SUB not in str(member_read.body)

    # A non-assigner PM is 403.
    set_caller(PM_SECOND_CALLER)
    refused = call(
        "GET", f"{ASSIGNMENT_TARGET}?customerProjectId={group_project}"
    )
    _assert_error(refused, 403, "Forbidden")
    assert GROUP_MEMBER_SUB not in str(refused.body)

    # Platform admin: both the person list and the group list are 200.
    set_caller(ADMIN_CALLER)
    admin_people = call(
        "GET", f"{ASSIGNMENT_TARGET}?customerProjectId={group_project}"
    )
    assert admin_people.status == 200, admin_people.body
    admin_groups = call(
        "GET", f"{ASSIGNMENT_TARGET}?customerProjectId={group_project}&kind=group"
    )
    assert admin_groups.status == 200, admin_groups.body
    by_id = {entry["id"]: entry for entry in admin_groups.body}
    assert by_id[str(GROUP_G1_ID)]["displayName"] == GROUP_G1_NAME
    assert by_id[str(GROUP_G2_ID)]["displayName"] == GROUP_G2_NAME
    for entry in admin_groups.body:
        assert set(entry) <= {"id", "kind", "displayName"}

    # Owning PM's transfer list for a person-owned project (ProjectRecord
    # targetOwner = the owner, caller is the owner) → 200.
    set_caller(PM_CALLER)
    owner_list = call("GET", f"{ASSIGNMENT_TARGET}?customerProjectId={owned}")
    assert owner_list.status == 200, owner_list.body
    assert PM_SECOND_SUB in {entry["id"] for entry in owner_list.body}

    # A non-owner PM reading the same list → 403.
    set_caller(PM_SECOND_CALLER)
    non_owner = call("GET", f"{ASSIGNMENT_TARGET}?customerProjectId={owned}")
    _assert_error(non_owner, 403, "Forbidden")


# ---------------------------------------------------------------------------
# B6. Rules, task reassignment and non-owner transfer with real Cedar
# ---------------------------------------------------------------------------


def test_router__rule_group_target_pgm_deny_admin_allow_and_task_owner_omitted_deny(
    _real_cedar_router: RealCedarPolicyClient,
) -> None:
    """Spec 'A program manager cannot maintain a rule targeting a user group',
    'A group admin cannot reassign a task on a group-owned project', 'A
    transfer by a non-owner names the failing authority' and the omitted
    ``targetOwner`` guard: PGM naming a group target is 403 with the rules
    unchanged; admin 201; a group admin's task reassignment on a group-owned
    project is 403 by absence (not an evaluation error) while admin
    reassigns 200 with one task event; a non-owner PM transfer is 403 naming
    the authority with the owner unchanged."""
    _g1()
    # PGM group-target rule → 403, no rule row written.
    set_caller(PGM_CALLER)
    pgm_rule = call(
        "POST",
        ASSIGNMENT_RULES,
        headers=_idem("sec-pgm-group-rule"),
        json_body={
            "priority": 1,
            "customerExternalId": CUSTOMER_A,
            "targetGroupId": str(GROUP_G1_ID),
        },
    )
    _assert_error(pgm_rule, 403, "Forbidden")
    assert table_rows("project_assignment_rule") == []

    # Admin group-target rule → 201.
    set_caller(ADMIN_CALLER)
    admin_rule = call(
        "POST",
        ASSIGNMENT_RULES,
        headers=_idem("sec-admin-group-rule"),
        json_body={
            "priority": 1,
            "customerExternalId": CUSTOMER_A,
            "targetGroupId": str(GROUP_G1_ID),
        },
    )
    assert admin_rule.status == 201, admin_rule.body
    assert admin_rule.body["targetGroupId"] == str(GROUP_G1_ID)
    assert admin_rule.body.get("targetUserId") is None

    # Task on a group-owned project: owner null (no targetOwner context).
    group_project = seed_group_project(GROUP_G1_ID, customer=CUSTOMER_A, name="Queued")
    task_id = uuid.uuid4()
    _seed_task(task_id, group_project, owner=None)

    # Group admin task reassignment: ProjectRecord without targetOwner →
    # implicit deny 403 (never 500), owner unchanged, no task event.
    set_caller(GROUP_ADMIN_CALLER)
    gadmin_task = call(
        "POST",
        f"{PROJECT_TASKS}/{task_id}/transfer",
        headers=_idem("sec-gadmin-task"),
        json_body={"targetOwner": PM_SECOND_SUB},
    )
    _assert_error(gadmin_task, 403, "Forbidden")
    assert _task_events() == []

    # Admin reassigns the task → 200, one task event.
    set_caller(ADMIN_CALLER)
    admin_task = call(
        "POST",
        f"{PROJECT_TASKS}/{task_id}/transfer",
        headers=_idem("sec-admin-task"),
        json_body={"targetOwner": PM_SECOND_SUB},
    )
    assert admin_task.status == 200, admin_task.body
    assert admin_task.body["owner"] == PM_SECOND_SUB
    assert admin_task.body["ownerDisplayName"] == "pm-second@example.com"
    assert len(_task_events()) == 1

    # Non-owner PM transfer on a person-owned project: 403 naming the authority.
    person_project = seed_project(
        uuid.uuid4(),
        customer=CUSTOMER_A,
        name="Owned",
        owner_user_id=PM_CALLER.subject,
    )
    set_caller(PM_SECOND_CALLER)
    non_owner = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{person_project}/transfer",
        headers=_idem("sec-transfer-nonowner"),
        json_body={"targetOwner": PM_SECOND_SUB},
    )
    _assert_error(non_owner, 403, "Forbidden")
    assert non_owner.body["message"] == (
        f"{PM_SECOND_SUB} may not transfer a project it does not own or oversee"
    )
    assert _owner_user(person_project) == PM_CALLER.subject
    assert _history(person_project) == []
    assert _assignment_events() == []


# ---------------------------------------------------------------------------
# B7. Fail closed: policy/directory outage, no-event refusal, M2M
# ---------------------------------------------------------------------------


def test_router__outages_fail_closed_503_and_refusals_publish_no_event(
    _real_cedar_router: RealCedarPolicyClient,
) -> None:
    """Policy outage and directory failure each answer 503 with a TMF Error,
    change nothing and publish nothing; a Cedar refusal writes no outbox row
    and publishes no event; an M2M Client is denied 403 on every new route."""
    _g1()
    project_id = seed_group_project(GROUP_G1_ID, customer=CUSTOMER_A, name="Queued")

    # Policy outage: 503 PolicyServiceUnavailable, owner unchanged, no event.
    deps.set_vp_client(_RaisingPolicyClient())
    set_caller(GROUP_MEMBER_CALLER)
    outage = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{project_id}/claim",
        headers=_idem("sec-policy-outage"),
    )
    _assert_error(outage, 503, "PolicyServiceUnavailable")
    assert _owner_group(project_id) == str(GROUP_G1_ID)
    assert _history(project_id) == []
    assert table_rows("project_outbox") == []
    assert _assignment_events() == []

    queue_outage = call("GET", GROUP_QUEUE)
    _assert_error(queue_outage, 503, "PolicyServiceUnavailable")
    assert not isinstance(queue_outage.body, list)

    # Restore real Cedar and inject a directory failure on the membership read.
    deps.set_vp_client(_real_cedar_router)
    dsql()._fail_on = "SELECT group_id FROM identity_user_group_member"
    directory_failure = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{project_id}/claim",
        headers=_idem("sec-directory-failure"),
    )
    _assert_error(directory_failure, 503, "ServiceUnavailable")
    assert "identity directory is unreachable" in directory_failure.body["message"].lower()
    assert _owner_group(project_id) == str(GROUP_G1_ID)
    assert _assignment_events() == []
    dsql()._fail_on = None

    # A real-Cedar refusal publishes nothing.
    set_caller(PM_CALLER)
    refused = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{project_id}/claim",
        headers=_idem("sec-refusal-no-event"),
    )
    _assert_error(refused, 403, "Forbidden")
    assert table_rows("project_outbox") == []
    assert _assignment_events() == []

    # internalReadOnly: denied 403 on every mutation route (no change, no
    # event) and on the group queue.
    set_caller(INTERNAL_READ_ONLY_CALLER)
    for method, path, body in (
        ("GET", GROUP_QUEUE, None),
        (
            "POST",
            f"{CUSTOMER_PROJECTS}/{project_id}/assign",
            {"targetGroupId": str(GROUP_G1_ID)},
        ),
        ("POST", f"{CUSTOMER_PROJECTS}/{project_id}/claim", None),
    ):
        ro_denied = call(method, path, headers=_idem("sec-ro"), json_body=body)
        _assert_error(ro_denied, 403, "Forbidden")
    assert _owner_group(project_id) == str(GROUP_G1_ID)
    assert _history(project_id) == []
    assert _assignment_events() == []

    # M2M Client: denied 403 on every new route (no data, no change).
    set_caller(PM_M2M_CALLER)
    for method, path, body in (
        ("GET", GROUP_QUEUE, None),
        ("GET", f"{ASSIGNMENT_TARGET}?customerProjectId={project_id}", None),
        (
            "POST",
            f"{CUSTOMER_PROJECTS}/{project_id}/assign",
            {"targetGroupId": str(GROUP_G1_ID)},
        ),
        ("POST", f"{CUSTOMER_PROJECTS}/{project_id}/claim", None),
        (
            "POST",
            f"{CUSTOMER_PROJECTS}/{project_id}/transfer",
            {"targetGroupId": str(GROUP_G1_ID)},
        ),
        (
            "POST",
            ASSIGNMENT_RULES,
            {"priority": 9, "customerExternalId": CUSTOMER_A, "targetGroupId": str(GROUP_G1_ID)},
        ),
    ):
        denied = call(method, path, headers=_idem("sec-m2m"), json_body=body)
        _assert_error(denied, 403, "Forbidden")
        assert not isinstance(denied.body, list)
    assert _owner_group(project_id) == str(GROUP_G1_ID)
    assert _history(project_id) == []
    assert _assignment_events() == []


# ===========================================================================
# C. Deletion guard (ADV-3) and no publishing key in config/bundle
# ===========================================================================


from identity_wsgi import (  # noqa: E402 - imported after the PM harness checks
    GROUP_ADMIN_CALLER as IDENTITY_GROUP_ADMIN_CALLER,
    PM_GUARD_MALFORMED_VALUES,
    PM_GUARD_POLICY_CONFIGURATION_MESSAGE,
    PM_GUARD_UNREACHABLE_MESSAGE,
    PM_GUARD_VALID_BASE,
    call as identity_call,
    caller_injection as identity_caller_injection,
    pm_guard_requests,
    reset_harness as identity_reset_harness,
    seed_group as identity_seed_group,
    set_pm_endpoint_parameter,
    set_pm_guard_empty,
    set_pm_guard_projects,
    set_pm_guard_status,
    table_rows as identity_table_rows,
)


def test_security__deletion_guard_409_503_nothing_deleted_and_ssm_base_url_validation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Spec 'A user group that owns projects cannot be deleted' / ADV-3: a
    non-member non-admin is refused before any guard request; 409
    GroupOwnsProjects and 503 leave the group and its children intact and
    write no ``userGroup.delete`` audit row; every malformed SSM value shape
    (``http://``, another host, port, userinfo, path, query, fragment, non-URL,
    empty) is 503 ``The policy configuration is unavailable`` with no request
    made, no token sent and the value never logged."""
    import logging

    identity_reset_harness()
    _clear_idempotency_tables()
    # The identity-access handler's cached IdempotencyGateway must bind to the
    # identity-access table, not this module's project-management table (F-1,
    # m-6066): a later tests/security/test_user_groups.py creates only
    # galaxy-idempotency-contract.
    with _identity_idempotency_env(), identity_caller_injection():
        # Non-admin refused before any guard request.
        group_id = identity_seed_group(
            "Connectivity PMs", admins=["group-admin-contract-sub"]
        )
        set_pm_guard_projects([("proj-1", "Acme Phase 3")], total=1)
        from identity_wsgi import set_caller as identity_set_caller

        identity_set_caller(IDENTITY_GROUP_ADMIN_CALLER)
        non_admin = identity_call(
            "DELETE",
            f"/tmf-api/identityAccessManagement/v1/userGroup/{group_id}",
            headers={"Idempotency-Key": "sec-guard-nonadmin"},
        )
        assert non_admin.status == 403, non_admin.body
        assert set(non_admin.body) <= _TMF_ERROR_KEYS
        assert non_admin.headers.get("x-correlation-id")
        assert pm_guard_requests() == []
        assert identity_table_rows("identity_user_group")
        assert not [
            row
            for row in identity_table_rows("identity_audit_entry")
            if row.get("action") == "userGroup.delete"
        ]

        # Admin 409: nothing deleted, no audit row, message names the project.
        from identity_wsgi import ADMIN_CALLER as identity_admin, set_caller

        set_caller(identity_admin)
        blocked = identity_call(
            "DELETE",
            f"/tmf-api/identityAccessManagement/v1/userGroup/{group_id}",
            headers={"Idempotency-Key": "sec-guard-409"},
        )
        assert blocked.status == 409, blocked.body
        assert set(blocked.body) <= _TMF_ERROR_KEYS
        assert blocked.body["reason"] == "GroupOwnsProjects"
        assert "proj-1" in blocked.body["message"]
        assert blocked.headers.get("x-correlation-id")
        assert identity_table_rows("identity_user_group")
        assert identity_table_rows("identity_user_group_admin")
        assert not [
            row
            for row in identity_table_rows("identity_audit_entry")
            if row.get("action") == "userGroup.delete"
        ]

        # 503 unreachable: nothing deleted, key reusable after recovery.
        set_pm_guard_status(500)
        failed = identity_call(
            "DELETE",
            f"/tmf-api/identityAccessManagement/v1/userGroup/{group_id}",
            headers={"Idempotency-Key": "sec-guard-503"},
        )
        assert failed.status == 503, failed.body
        assert failed.body["reason"] == "ServiceUnavailable"
        assert failed.body["message"] == PM_GUARD_UNREACHABLE_MESSAGE
        assert identity_table_rows("identity_user_group")
        assert not [
            row
            for row in identity_table_rows("identity_audit_entry")
            if row.get("action") == "userGroup.delete"
        ]
        set_pm_guard_empty()
        retried = identity_call(
            "DELETE",
            f"/tmf-api/identityAccessManagement/v1/userGroup/{group_id}",
            headers={"Idempotency-Key": "sec-guard-503"},
        )
        assert retried.status == 204, retried.body
        assert identity_table_rows("identity_user_group") == []

        # Every malformed SSM value: 503 policy configuration unavailable, no
        # request, no token, nothing deleted, value never logged.
        identity_reset_harness()
        _clear_idempotency_tables()
        group_id = identity_seed_group(
            "Connectivity PMs", admins=["group-admin-contract-sub"]
        )
        set_caller(identity_admin)
        for index, value in enumerate(PM_GUARD_MALFORMED_VALUES):
            set_pm_endpoint_parameter(value)
            caplog.clear()
            with caplog.at_level(logging.DEBUG, logger="identity_access"):
                refused = identity_call(
                    "DELETE",
                    f"/tmf-api/identityAccessManagement/v1/userGroup/{group_id}",
                    headers={"Idempotency-Key": f"sec-guard-ssm-{index}"},
                )
            assert refused.status == 503, refused.body
            assert refused.body["reason"] == "ServiceUnavailable"
            assert refused.body["message"] == PM_GUARD_POLICY_CONFIGURATION_MESSAGE
            assert pm_guard_requests() == []
            assert all(
                "Authorization" not in request["headers"]
                for request in pm_guard_requests()
            )
            if value:
                assert value not in caplog.text
                assert value not in str(refused.body)
            assert "contract-token" not in caplog.text
            assert "contract-token" not in str(refused.body)
            assert identity_table_rows("identity_user_group")
        # The valid value runs the guard read and the delete (204).
        set_pm_guard_empty()
        set_pm_endpoint_parameter(PM_GUARD_VALID_BASE)
        recovered = identity_call(
            "DELETE",
            f"/tmf-api/identityAccessManagement/v1/userGroup/{group_id}",
            headers={"Idempotency-Key": "sec-guard-ssm-0"},
        )
        assert recovered.status == 204, recovered.body
        assert len(pm_guard_requests()) == 1


def test_security__runtime_config_and_portal_bundle_carry_no_publishing_key() -> None:
    """Spec 'The published configuration and loaded code carry no publishing
    key' (project-portal) and the Studio config: the hosting stack's runtime
    config never carries the AppSync publish key or any secret value; the
    Portal bundle reads the live channel address from ``/runtime-config.js``
    as a public identifier only; the publish key stays in Secrets Manager and
    the bridge Lambda."""
    hosting = (ROOT / "infra" / "lib" / "web-hosting-stack.ts").read_text()
    events_stack = (ROOT / "infra" / "lib" / "portal-events-stack.ts").read_text()

    # The hosting stack's runtime configs carry no API key/secret/token name or
    # value.
    assert "events-api-key" not in hosting
    assert "apiKey" not in hosting
    assert "APPSYNC_API_KEY" not in hosting
    assert "SecretValue" not in hosting
    # The only Portal live-channel config key is the public address.
    assert "VITE_APPSYNC_EVENTS_URL: liveChannelUrl" in hosting
    # The publish key secret lives only in the events stack's bridge.
    assert "EVENTS_API_KEY_SECRET_NAME" in events_stack
    assert "apiKeyConfig" in events_stack

    # The Portal source carries no hardcoded AppSync API key and reads the
    # channel address from the injected runtime config.
    for path in sorted((ROOT / "apps" / "project-portal" / "src").rglob("*.ts*")):
        text = path.read_text()
        assert "da2-" not in text, f"AppSync API key literal in {path}"
        assert "APPSYNC_API_KEY" not in text, f"publishing key name in {path}"
    portal_config = (
        ROOT / "apps" / "project-portal" / "src" / "lib" / "auth" / "config.ts"
    ).read_text()
    assert "VITE_APPSYNC_EVENTS_URL" in portal_config
