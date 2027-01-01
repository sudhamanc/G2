"""Real-Cedar policy tests for add-pm-assignment-and-checklists (task 12.4).

Two layers, both against the **real Cedar engine** (``cedarpy``, the Rust
reference implementation — the m-0015 build-verification lesson):

1. **Policy-text matrix** — the deployed policy statements (identity stack
   ``adminFullAccess`` + the ten project-management-stack permits of tasks
   11.2 / 11.8, mirrored from the stack source and drift-guarded) are evaluated
   directly: the ``UnassignedQueue`` dual-action permit, ``ProjectRecord``
   owning-PM vs non-owner with the helper's inline ``User`` entity carrying
   ``roles`` **and** ``sub`` (m-3425 — a roles-only entity reproduces the
   deny), ``MyFollowUps`` role-free read for every signed-in user with
   ``Client`` refused (m-3426), the PGM oversight permits (TM-3 rule scoping),
   template maintenance, the ``internalReadOnly`` read-any/deny-by-absence
   matrix, unassignment revoking oversight on the next decision and the
   camelCase role vocabulary.

2. **Router decisions with real Cedar** — a policy client that evaluates the
   same policy text with cedarpy is wired into the real
   ``project_management_router`` handler pipeline over
   ``tests/contract/project_management_wsgi`` (the identity directory, fake
   DSQL, moto idempotency table). This exercises the **real** policy helper
   (``galaxy_common.policy.authorize``) end to end: the inline ``User`` entity
   it sends (``roles`` + ``sub``), the decision-time supervision resolution
   (``identity_program_assignment`` → ``supervisedPMs`` + the
   ``assignedCustomers`` union) and the fail-closed 403/503 shapes.

Run (from the repository root)::

    uv run --with cedarpy pytest tests/security/test_pm_assignment_policy.py -q
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))

# The harness import MUST come first (it inserts the service source path and
# sets the environment the handlers read at import) — deliberately not
# isort-ordered (I001 suppressed).
from project_management_wsgi import (  # noqa: I001
    ADMIN_CALLER,
    IDEMPOTENCY_TABLE,
    INTERNAL_READ_ONLY_CALLER,
    NO_ROLE_CALLER,
    ORDER_OPERATIONS_CALLER,
    PGM_CALLER,
    PM_CALLER,
    PM_M2M_CALLER,
    PM_SECOND_SUB,
    PGM_SUB,
    PROJ_A_ID,
    PROJ_B_ID,
    TASK_1_ID,
    call,
    caller_injection,
    dsql,
    idempotency_table_env,
    reset_harness,
    set_caller,
)
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult
from project_management import deps

BASE = "/tmf-api/projectManagement/v5"

#: The project-management M2M client id used as a Client principal fixture.
PM_M2M_CLIENT_ID = PM_M2M_CALLER.subject

#: A caller holding an internal-engineering role but no project role.
INTEGRATION_ENGINEER_CALLER = type(NO_ROLE_CALLER)(
    kind="user", subject="ie-contract-sub", roles=("integrationEngineer",)
)


def _cedarpy() -> Any:
    """Import cedarpy (the Rust Cedar engine) or None when absent."""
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
# The deployed policy text (mirrors infra/lib/{identity,project-management}-
# stack.ts; guarded against drift by test_cedar_policy_text_matches_the_stacks)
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
  when { principal is User && resource is ProjectRecord &&
    ((principal.roles.contains("customerProjectManager")
      && context.targetOwner == principal.sub
      && context.assignedCustomers.contains(context.targetCustomer))
    || (principal.roles.contains("programManager")
      && context.supervisedPMs.contains(context.targetOwner))) };
permit(principal, action == GalaxyIdentity::Action::"manageProjectAssignment", resource)
  when { principal is User && resource is ProjectAssignmentRule
    && principal.roles.contains("programManager")
    && context.assignedCustomers.contains(context.targetCustomer)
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
"""

#: The Cedar reference schema (identity stack entityTypes/actions): User with
#: roles + sub, the resource entity types and the three actions. The request
#: context is validated by the handler-side helper semantics elsewhere, so the
#: engine evaluates the policy with schema-free context (a missing attribute
#: is `has` false — matching the deployed VP optional-context behaviour for
#: the rule-read `has` guards).
_CEDAR_SCHEMA = {
    "GalaxyIdentity": {
        "entityTypes": {
            "User": {
                "shape": {
                    "type": "Record",
                    "attributes": {
                        "roles": {"type": "Set", "element": {"type": "String"}},
                        # Optional here so a roles-only entity (the pre-m-3425
                        # helper shape) can be built to reproduce the deny: the
                        # deployed store has schema validation OFF, where a
                        # missing `sub` is an evaluation error → deny anyway.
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
                    ],
                }
            },
        },
    }
}

_QUALIFY_RE = None


def _build_cedar_engine() -> tuple[Any, Any]:
    """Build the real-Cedar policy set + schema handles for the deployed
    policy text. Bare entity-type references (``User`` / ``Client`` / the
    resource types) are namespace-qualified for cedarpy's standalone parser;
    the Verified Permissions single-namespace binding resolves them to the
    same ``GalaxyIdentity`` namespace."""
    import re

    from cedarpy import PolicySet, Schema

    text = _DEPLOYED_POLICY_TEXT
    text = re.sub(
        r"(?<!:)\b(User|Client|ProjectCollection|ProjectRecord|UnassignedQueue|"
        r"ProjectAssignmentRule|ProjectChecklistTemplate|MyFollowUps)\b",
        r"GalaxyIdentity::\1",
        text,
    )
    policy_set = PolicySet.from_str(text)
    schema = Schema.from_json_str(json.dumps(_CEDAR_SCHEMA))
    return policy_set, schema


def _entities_handle(
    schema: Any,
    inline_user: dict[str, Any] | list[dict[str, Any]] | None,
) -> Any:
    """Build the Cedar entities handle from the VP inline entity list."""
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
            if "long" in value:
                out[key] = value["long"]
                continue
            if "boolean" in value:
                out[key] = value["boolean"]
                continue
        out[key] = value
    return out


def _cedar_decide(
    policy_set: Any,
    schema: Any,
    *,
    principal_type: str = "User",
    principal_id: str = "pm-1",
    roles: tuple[str, ...] = ("customerProjectManager",),
    sub: str | None = None,
    action: str = "readProjectData",
    resource_type: str = "ProjectRecord",
    resource_id: str = "proj-1",
    context: dict[str, Any] | None = None,
) -> str:
    """Evaluate one authorization request with the real Cedar engine."""
    from cedarpy import is_authorized

    if principal_type == "User":
        inline: list[dict[str, Any]] | None = [
            {
                "identifier": {"entityType": "User", "entityId": principal_id},
                "attributes": {
                    "roles": {"set": [{"string": role} for role in roles]},
                    "sub": {"string": sub if sub is not None else principal_id},
                },
            }
        ]
    else:
        inline = None
    entities = _entities_handle(schema, inline)
    request = {
        "principal": f'GalaxyIdentity::{principal_type}::"{principal_id}"',
        "action": f'GalaxyIdentity::Action::"{action}"',
        "resource": f'GalaxyIdentity::{resource_type}::"{resource_id}"',
        "context": _flatten_context(context or {}),
    }
    decision = is_authorized(
        request, policy_set, entities, None
    ).decision  # schema-free context (see module docstring)
    return str(getattr(decision, "name", decision))


@pytest.fixture(scope="module")
def cedar() -> tuple[Any, Any]:
    return _build_cedar_engine()


# ===========================================================================
# A. The policy-text matrix (real Cedar engine)
# ===========================================================================


def test_policy__unassigned_queue_dual_action_permit_matrix(
    cedar: tuple[Any, Any],
) -> None:
    """The single role-only ``UnassignedQueue`` permit covers BOTH
    ``readProjectData`` (queue list) and ``manageProjectAssignment`` (claim /
    first assign) for customerProjectManager / programManager / admin only;
    internalReadOnly, orderOperations, integrationEngineer, role-less and
    Client principals are denied (403) and a queue entry grants no project
    access (the direct ProjectRecord read stays denied)."""
    policy_set, schema = cedar

    for roles, label in (
        (("customerProjectManager",), "PM"),
        (("programManager",), "PGM"),
        (("admin",), "admin"),
    ):
        for action in ("readProjectData", "manageProjectAssignment"):
            assert (
                _cedar_decide(
                    policy_set,
                    schema,
                    roles=roles,
                    action=action,
                    resource_type="UnassignedQueue",
                    resource_id="collection",
                )
                == "Allow"
            ), f"{label} {action} on UnassignedQueue must allow"

    for roles, label in (
        (("internalReadOnly",), "internalReadOnly"),
        (("orderOperations",), "orderOperations"),
        (("integrationEngineer",), "integrationEngineer"),
        ((), "role-less"),
    ):
        for action in ("readProjectData", "manageProjectAssignment"):
            assert (
                _cedar_decide(
                    policy_set,
                    schema,
                    roles=roles,
                    action=action,
                    resource_type="UnassignedQueue",
                    resource_id="collection",
                )
                == "Deny"
            ), f"{label} {action} on UnassignedQueue must deny"

    # Client principals never subscribe to the queue or claim a project.
    for action in ("readProjectData", "manageProjectAssignment"):
        assert (
            _cedar_decide(
                policy_set,
                schema,
                principal_type="Client",
                principal_id=PM_M2M_CLIENT_ID,
                action=action,
                resource_type="UnassignedQueue",
                resource_id="collection",
            )
            == "Deny"
        )

    # A queue entry grants NO project access: the PM covers c-1 only and the
    # queued project belongs to c-2 → a direct ProjectRecord read is denied.
    assert (
        _cedar_decide(
            policy_set,
            schema,
            roles=("customerProjectManager",),
            principal_id="pm-1",
            action="readProjectData",
            resource_type="ProjectRecord",
            resource_id="proj-9",
            context={"assignedCustomers": ["c-1"], "targetCustomer": "c-2"},
        )
        == "Deny"
    )
    # The queue claim itself is role-only (the coverage guard is the handler's
    # 400 InvalidTarget, not a Cedar condition — m-3426(a)).
    assert (
        _cedar_decide(
            policy_set,
            schema,
            roles=("customerProjectManager",),
            principal_id="pm-1",
            action="manageProjectAssignment",
            resource_type="UnassignedQueue",
            resource_id="proj-9",
        )
        == "Allow"
    )


def test_policy__owning_pm_allow_vs_non_owner_deny_with_sub_entity(
    cedar: tuple[Any, Any],
) -> None:
    """The owning-PM ``ProjectRecord`` permit keys off ``context.targetOwner ==
    principal.sub`` (m-3425): the inline ``User`` entity with ``roles`` AND
    ``sub`` allows the current owner on a project of an assigned customer,
    denies a non-owner; a **roles-only** entity (no ``sub``) reproduces the
    pre-fix deny (the load-bearing attribute). A supervisor's permit uses
    ``supervisedPMs`` instead."""
    policy_set, schema = cedar
    context = {
        "assignedCustomers": ["c-1"],
        "targetCustomer": "c-1",
        "targetOwner": "pm-1",
    }

    owner_allow = _cedar_decide(
        policy_set,
        schema,
        principal_id="pm-1",
        roles=("customerProjectManager",),
        sub="pm-1",
        action="manageProjectAssignment",
        resource_type="ProjectRecord",
        resource_id="proj-1",
        context=context,
    )
    non_owner_deny = _cedar_decide(
        policy_set,
        schema,
        principal_id="pm-2",
        roles=("customerProjectManager",),
        sub="pm-2",
        action="manageProjectAssignment",
        resource_type="ProjectRecord",
        resource_id="proj-1",
        context=context,
    )
    assert owner_allow == "Allow"
    assert non_owner_deny == "Deny"

    # Explicitly build a roles-only entity (no sub attribute) to reproduce the
    # m-3425 defect class the helper fix closed: `context.targetOwner ==
    # principal.sub` evaluates to an error/deny without the sub attribute.
    from cedarpy import Entities, is_authorized

    roles_only = Entities.from_json_str(
        json.dumps(
            [
                {
                    "uid": {"__entity": {"type": "GalaxyIdentity::User", "id": "pm-1"}},
                    "attrs": {"roles": ["customerProjectManager"]},
                    "parents": [],
                }
            ]
        ),
        schema,
    )
    request = {
        "principal": 'GalaxyIdentity::User::"pm-1"',
        "action": 'GalaxyIdentity::Action::"manageProjectAssignment"',
        "resource": 'GalaxyIdentity::ProjectRecord::"proj-1"',
        "context": context,
    }
    decision = is_authorized(request, policy_set, roles_only, None).decision
    assert str(getattr(decision, "name", decision)) == "Deny"

    # Customer scope still applies to the owner: unassigned customer → deny.
    owner_uncovered = _cedar_decide(
        policy_set,
        schema,
        principal_id="pm-1",
        roles=("customerProjectManager",),
        sub="pm-1",
        action="manageProjectAssignment",
        resource_type="ProjectRecord",
        resource_id="proj-2",
        context={
            "assignedCustomers": ["c-1"],
            "targetCustomer": "c-2",
            "targetOwner": "pm-1",
        },
    )
    assert owner_uncovered == "Deny"

    # Supervising PGM: targetOwner in supervisedPMs allows, otherwise denies.
    pgm_context = {
        "assignedCustomers": ["c-1"],
        "supervisedPMs": ["pm-1"],
        "targetCustomer": "c-1",
        "targetOwner": "pm-1",
    }
    assert (
        _cedar_decide(
            policy_set,
            schema,
            principal_id="pgm-1",
            roles=("programManager",),
            action="manageProjectAssignment",
            resource_type="ProjectRecord",
            resource_id="proj-1",
            context=pgm_context,
        )
        == "Allow"
    )
    assert (
        _cedar_decide(
            policy_set,
            schema,
            principal_id="pgm-1",
            roles=("programManager",),
            action="manageProjectAssignment",
            resource_type="ProjectRecord",
            resource_id="proj-1",
            context={**pgm_context, "targetOwner": "pm-2"},
        )
        == "Deny"
    )
    assert (
        _cedar_decide(
            policy_set,
            schema,
            principal_id="pm-1",
            roles=("customerProjectManager",),
            action="manageProjectAssignment",
            resource_type="ProjectRecord",
            resource_id="proj-1",
            context={**pgm_context, "targetOwner": "pm-2"},
        )
        == "Deny"
    )


def test_policy__my_followups_role_free_for_signed_in_users_client_refused(
    cedar: tuple[Any, Any],
) -> None:
    """m-3426 (b): ``listMyFollowUps`` authorizes ``readProjectData`` on the
    role-free ``MyFollowUps`` resource — every signed-in User (role-less,
    orderOperations, integrationEngineer, internalReadOnly, PM, PGM, admin)
    is allowed; an M2M ``Client`` is denied. Those same roles keep 403 on the
    delivered project collections and the queue (no widening)."""
    policy_set, schema = cedar

    for roles, label in (
        ((), "role-less"),
        (("orderOperations",), "orderOperations"),
        (("integrationEngineer",), "integrationEngineer"),
        (("internalReadOnly",), "internalReadOnly"),
        (("customerProjectManager",), "customerProjectManager"),
        (("programManager",), "programManager"),
        (("admin",), "admin"),
    ):
        assert (
            _cedar_decide(
                policy_set,
                schema,
                roles=roles,
                action="readProjectData",
                resource_type="MyFollowUps",
                resource_id="collection",
            )
            == "Allow"
        ), f"{label} must read own follow-ups"

    for principal_type, principal_id in (
        ("Client", PM_M2M_CLIENT_ID),
        ("Client", "client-someone-else-m2m"),
    ):
        assert (
            _cedar_decide(
                policy_set,
                schema,
                principal_type=principal_type,
                principal_id=principal_id,
                action="readProjectData",
                resource_type="MyFollowUps",
                resource_id="collection",
            )
            == "Deny"
        ), "M2M Client principals are refused the own-follow-ups read"

    # No widening: those roles keep 403 on the delivered collections and queue.
    for roles in (("orderOperations",), ("integrationEngineer",), ()):
        assert (
            _cedar_decide(
                policy_set,
                schema,
                roles=roles,
                action="readProjectData",
                resource_type="ProjectCollection",
                resource_id="collection",
            )
            == "Deny"
        )
        assert (
            _cedar_decide(
                policy_set,
                schema,
                roles=roles,
                action="readProjectData",
                resource_type="UnassignedQueue",
                resource_id="collection",
            )
            == "Deny"
        )
    # internalReadOnly: read-any on the delivered pair, queue still denied.
    assert (
        _cedar_decide(
            policy_set,
            schema,
            roles=("internalReadOnly",),
            action="readProjectData",
            resource_type="ProjectCollection",
            resource_id="collection",
        )
        == "Allow"
    )
    assert (
        _cedar_decide(
            policy_set,
            schema,
            roles=("internalReadOnly",),
            action="readProjectData",
            resource_type="UnassignedQueue",
            resource_id="collection",
        )
        == "Deny"
    )


def test_policy__pgm_oversight_read_assign_and_rule_scope_matrix(
    cedar: tuple[Any, Any],
) -> None:
    """identity-access › 'Program managers oversee the projects of assigned
    project managers' + TM-3 rule scope: a PGM reads/assigns only the projects
    of supervised PMs (its decision-time ``assignedCustomers`` union and
    ``supervisedPMs``), and rule maintenance only for a supervised-coverage
    customer AND a supervised-PM target; out-of-scope is denied; admin rides
    the blanket; unassignment (empty supervisedPMs) revokes oversight on the
    next decision."""
    policy_set, schema = cedar
    pgm = {"assignedCustomers": ["c-1"], "supervisedPMs": ["pm-1"]}

    # Oversight read: supervised PM's c-1 project allowed; out-of-scope c-2 denied.
    assert (
        _cedar_decide(
            policy_set,
            schema,
            principal_id="pgm-1",
            roles=("programManager",),
            action="readProjectData",
            resource_type="ProjectRecord",
            resource_id="proj-1",
            context={**pgm, "targetCustomer": "c-1"},
        )
        == "Allow"
    )
    assert (
        _cedar_decide(
            policy_set,
            schema,
            principal_id="pgm-1",
            roles=("programManager",),
            action="readProjectData",
            resource_type="ProjectRecord",
            resource_id="proj-9",
            context={**pgm, "targetCustomer": "c-2"},
        )
        == "Deny"
    )
    # After unassignment: supervisedPMs is empty and the union has no customers.
    revoked = {"assignedCustomers": [], "supervisedPMs": []}
    assert (
        _cedar_decide(
            policy_set,
            schema,
            principal_id="pgm-1",
            roles=("programManager",),
            action="readProjectData",
            resource_type="ProjectRecord",
            resource_id="proj-1",
            context={**revoked, "targetCustomer": "c-1"},
        )
        == "Deny"
    )

    # Rule maintenance: in-scope (supervised coverage customer + supervised PM
    # target) → Allow; out-of-scope customer → Deny; unsupervised target → Deny.
    assert (
        _cedar_decide(
            policy_set,
            schema,
            principal_id="pgm-1",
            roles=("programManager",),
            action="manageProjectAssignment",
            resource_type="ProjectAssignmentRule",
            resource_id="rule-1",
            context={
                **pgm,
                "targetCustomer": "c-1",
                "targetUserId": "pm-1",
            },
        )
        == "Allow"
    )
    assert (
        _cedar_decide(
            policy_set,
            schema,
            principal_id="pgm-1",
            roles=("programManager",),
            action="manageProjectAssignment",
            resource_type="ProjectAssignmentRule",
            resource_id="rule-1",
            context={
                **pgm,
                "targetCustomer": "c-2",
                "targetUserId": "pm-1",
            },
        )
        == "Deny"
    )
    assert (
        _cedar_decide(
            policy_set,
            schema,
            principal_id="pgm-1",
            roles=("programManager",),
            action="manageProjectAssignment",
            resource_type="ProjectAssignmentRule",
            resource_id="rule-1",
            context={
                **pgm,
                "targetCustomer": "c-1",
                "targetUserId": "pm-2",
            },
        )
        == "Deny"
    )
    # Unsupervised PM targeting themselves is out of scope too.
    assert (
        _cedar_decide(
            policy_set,
            schema,
            principal_id="pgm-2",
            roles=("programManager",),
            action="manageProjectAssignment",
            resource_type="ProjectAssignmentRule",
            resource_id="rule-2",
            context={
                "assignedCustomers": ["c-2"],
                "supervisedPMs": ["pm-3"],
                "targetCustomer": "c-2",
                "targetUserId": "pgm-2",
            },
        )
        == "Deny"
    )
    # Rule READ (no target context): PGM/admin allowed, the has-guards keep the
    # write shape from matching; PM / internalReadOnly / orderOps denied.
    for roles in (("programManager",), ("admin",)):
        assert (
            _cedar_decide(
                policy_set,
                schema,
                principal_id="pgm-1",
                roles=roles,
                action="manageProjectAssignment",
                resource_type="ProjectAssignmentRule",
                resource_id="rule-1",
                context={"assignedCustomers": [], "supervisedPMs": []},
            )
            == "Allow"
        )
    for roles in (
        ("customerProjectManager",),
        ("internalReadOnly",),
        ("orderOperations",),
        (),
    ):
        assert (
            _cedar_decide(
                policy_set,
                schema,
                principal_id="pm-1",
                roles=roles,
                action="manageProjectAssignment",
                resource_type="ProjectAssignmentRule",
                resource_id="rule-1",
                context={"assignedCustomers": ["c-1"], "supervisedPMs": []},
            )
            == "Deny"
        )
    # Admin is unscoped on rule writes.
    assert (
        _cedar_decide(
            policy_set,
            schema,
            principal_id="admin-1",
            roles=("admin",),
            action="manageProjectAssignment",
            resource_type="ProjectAssignmentRule",
            resource_id="rule-1",
            context={
                "assignedCustomers": [],
                "supervisedPMs": [],
                "targetCustomer": "c-9",
                "targetUserId": "u-9",
            },
        )
        == "Allow"
    )


def test_policy__checklist_template_maintenance_roles(cedar: tuple[Any, Any]) -> None:
    """Spec: 'Unauthorized template maintenance is refused': template CRUD is
    allowed only for admin and programManager; customerProjectManager,
    internalReadOnly, orderOperations and Client are denied."""
    policy_set, schema = cedar
    for roles in (("admin",), ("programManager",)):
        assert (
            _cedar_decide(
                policy_set,
                schema,
                principal_id="u-1",
                roles=roles,
                action="manageProjectAssignment",
                resource_type="ProjectChecklistTemplate",
                resource_id="tpl-1",
            )
            == "Allow"
        ), f"{roles} must maintain templates"
    for roles in (
        ("customerProjectManager",),
        ("internalReadOnly",),
        ("orderOperations",),
        ("integrationEngineer",),
        (),
    ):
        assert (
            _cedar_decide(
                policy_set,
                schema,
                principal_id="u-1",
                roles=roles,
                action="manageProjectAssignment",
                resource_type="ProjectChecklistTemplate",
                resource_id="tpl-1",
            )
            == "Deny"
        ), f"{roles} must not maintain templates"
    assert (
        _cedar_decide(
            policy_set,
            schema,
            principal_type="Client",
            principal_id=PM_M2M_CLIENT_ID,
            action="manageProjectAssignment",
            resource_type="ProjectChecklistTemplate",
            resource_id="tpl-1",
        )
        == "Deny"
    )


def test_policy__internal_read_only_matrix_deny_by_absence(
    cedar: tuple[Any, Any],
) -> None:
    """identity-access › 'Internal users have read-only visibility across all
    customers': readProjectData on ProjectCollection/ProjectRecord (any
    customer, overdue read-all) is allowed; EVERY mutation action on every
    resource and the queue read are denied — read never implies write."""
    policy_set, schema = cedar
    ro = ("internalReadOnly",)
    for resource_type in ("ProjectCollection", "ProjectRecord", "MyFollowUps"):
        assert (
            _cedar_decide(
                policy_set,
                schema,
                roles=ro,
                action="readProjectData",
                resource_type=resource_type,
                resource_id="collection",
                context={"assignedCustomers": [], "targetCustomer": "c-9"},
            )
            == "Allow"
        )
    assert (
        _cedar_decide(
            policy_set,
            schema,
            roles=ro,
            action="readProjectData",
            resource_type="UnassignedQueue",
            resource_id="collection",
        )
        == "Deny"
    )
    for resource_type in (
        "ProjectRecord",
        "UnassignedQueue",
        "ProjectAssignmentRule",
        "ProjectChecklistTemplate",
    ):
        assert (
            _cedar_decide(
                policy_set,
                schema,
                roles=ro,
                action="manageProjectAssignment",
                resource_type=resource_type,
                resource_id="x",
                context={
                    "assignedCustomers": ["c-1"],
                    "targetCustomer": "c-1",
                    "targetOwner": "ro-1",
                    "supervisedPMs": [],
                },
            )
            == "Deny"
        ), f"internalReadOnly manageProjectAssignment on {resource_type} must deny"
    assert (
        _cedar_decide(
            policy_set,
            schema,
            roles=ro,
            action="manageProjectData",
            resource_type="ProjectRecord",
            resource_id="proj-1",
            context={"assignedCustomers": ["c-1"], "targetCustomer": "c-1"},
        )
        == "Deny"
    )


def test_policy__role_vocabulary_is_camel_case_only(cedar: tuple[Any, Any]) -> None:
    """The role identifiers are exact camelCase strings: hyphenated aliases
    grant nothing (the delivery uses customerProjectManager / programManager /
    internalReadOnly / admin)."""
    policy_set, schema = cedar
    for bad_role, action, resource_type in (
        ("project-manager", "readProjectData", "ProjectCollection"),
        ("project-manager", "manageProjectAssignment", "UnassignedQueue"),
        ("program-manager", "readProjectData", "UnassignedQueue"),
        ("program-manager", "manageProjectAssignment", "ProjectChecklistTemplate"),
        ("internal-read-only", "readProjectData", "ProjectCollection"),
        ("internal-read-only", "readProjectData", "UnassignedQueue"),
    ):
        assert (
            _cedar_decide(
                policy_set,
                schema,
                roles=(bad_role,),
                action=action,
                resource_type=resource_type,
                resource_id="collection",
                context={"assignedCustomers": ["c-1"], "targetCustomer": "c-1"},
            )
            == "Deny"
        ), f"hyphenated role {bad_role} must not grant {action} on {resource_type}"


def test_cedar_policy_text_matches_the_stacks() -> None:
    """Drift guard: the mirrored statements must still exist in the two stacks
    (update ``_DEPLOYED_POLICY_TEXT`` when a statement changes)."""
    identity = (ROOT / "infra" / "lib" / "identity-stack.ts").read_text()
    pm = (ROOT / "infra" / "lib" / "project-management-stack.ts").read_text()
    fragments_identity = [
        "permit(principal, action, resource) when { principal is User && ",
        'principal.roles.contains("admin") };',
        "readProjectData: {",
        "resourceTypes: ['ProjectCollection', 'ProjectRecord', 'UnassignedQueue', 'MyFollowUps', 'GroupQueue']",
        "MyFollowUps: entityType()",
        "sub: { type: 'String' }",
    ]
    for fragment in fragments_identity:
        assert fragment in identity, f"identity-stack drifted: {fragment!r}"
    fragments_pm = [
        'principal.roles.contains("customerProjectManager")',
        "context.assignedCustomers.contains(context.targetCustomer)",
        'principal.roles.contains("orderOperations")',
        'GalaxyIdentity::Action::"readProjectData"',
        'GalaxyIdentity::Action::"manageProjectAssignment"',
        "context.targetOwner == principal.sub",
        "context.supervisedPMs.contains(context.targetOwner)",
        "resource is UnassignedQueue",
        "context.supervisedPMs.contains(context.targetUserId)",
        "!(context has targetCustomer)",
        "!(context has targetUserId)",
        "resource is ProjectChecklistTemplate",
        "resource is MyFollowUps",
        "ProjectManagementOwnFollowUpsRead",
        "principal is User && resource is MyFollowUps",
    ]
    for fragment in fragments_pm:
        assert fragment in pm, f"project-management-stack drifted: {fragment!r}"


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


def _clear_idempotency_table() -> None:
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    table = os.environ.get("IDEMPOTENCY_TABLE_NAME", IDEMPOTENCY_TABLE)
    desc = client.describe_table(TableName=table)["Table"]
    key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
    start_key: dict | None = None
    while True:
        resp = client.scan(
            TableName=table, **({"ExclusiveStartKey": start_key} if start_key else {})
        )
        for item in resp.get("Items", []):
            client.delete_item(TableName=table, Key={a: item[a] for a in key_attrs})
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            break


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_table() -> Any:
    import boto3
    from moto import mock_aws

    with idempotency_table_env(), mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=IDEMPOTENCY_TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield


@pytest.fixture(autouse=True)
def _real_cedar_router() -> Any:
    """Fresh harness + real Cedar policy client + empty idempotency table."""
    reset_harness()
    client = RealCedarPolicyClient()
    deps.set_vp_client(client)
    _clear_idempotency_table()
    with caller_injection():
        yield client


def _idem(key: str) -> dict[str, str]:
    return {"Idempotency-Key": key}


def _assert_error(result: Any, status: int, reason: str | None = None) -> None:
    assert result.status == status, (
        f"expected {status}, got {result.status}: {result.body}"
    )
    assert isinstance(result.body, dict)
    assert result.body.get("code") and result.body.get("reason")
    if reason is not None:
        assert result.body["reason"] == reason


def _seed_pgm_supervision(pm_sub: str = PM_CALLER.subject) -> None:
    """Seed pgm-contract-sub supervising pm-contract-sub in the identity
    directory (the decision-time supervision resolution reads it)."""
    dsql().seed(
        "identity_program_assignment",
        [
            {
                "id": "e0000000-0000-4000-8000-000000000001",
                "program_manager_user_id": PGM_SUB,
                "project_manager_user_id": pm_sub,
            }
        ],
    )


def _set_project_owner(project_id: Any, owner: str | None) -> None:
    for row in dsql().tables["project_customer_project"]:
        if str(row["id"]) == str(project_id):
            row["owner_user_id"] = owner
            row["execution_readiness"] = row.get("execution_readiness") or "pending"


def test_router__queue_read_and_claim_with_real_cedar() -> None:
    """Queue read + claim under the single ``UnassignedQueue`` dual-action
    permit: PM/PGM/admin allowed; internalReadOnly / orderOperations /
    role-less 403 with no entries disclosed; 401 without a token; a claim is
    authorized by Cedar then target-validated (the queue entry grants no
    project access — the direct read stays 403)."""
    # Allowed readers: PM, PGM (after supervision so it has an assigned union),
    # admin.
    _seed_pgm_supervision()
    for caller in (PM_CALLER, PGM_CALLER, ADMIN_CALLER):
        set_caller(caller)
        result = call("GET", f"{BASE}/unassignedQueue")
        assert result.status == 200, (caller.subject, result.body)
        assert isinstance(result.body, list)
    # Denied readers: internalReadOnly, orderOperations, role-less.
    for caller in (INTERNAL_READ_ONLY_CALLER, ORDER_OPERATIONS_CALLER, NO_ROLE_CALLER):
        set_caller(caller)
        result = call("GET", f"{BASE}/unassignedQueue")
        _assert_error(result, 403, "Forbidden")
        assert not isinstance(result.body, list), "a denial discloses no entries"
    # Unauthenticated → 401.
    unauth = call("GET", f"{BASE}/unassignedQueue", headers={"Authorization": None})
    _assert_error(unauth, 401, "MissingToken")

    # Claim allowed for a covering PM (Cedar UnassignedQueue managePermit →
    # target validation 200); denied 403 for every non-permitted role.
    set_caller(PM_CALLER)
    claimed = call(
        "POST",
        f"{BASE}/customerProject/{PROJ_A_ID}/claim",
        headers=_idem("key-rc-claim"),
    )
    assert claimed.status == 200, claimed.body
    assert claimed.body["ownerUserId"] == PM_CALLER.subject
    for caller in (INTERNAL_READ_ONLY_CALLER, ORDER_OPERATIONS_CALLER, NO_ROLE_CALLER):
        set_caller(caller)
        result = call(
            "POST",
            f"{BASE}/customerProject/{PROJ_B_ID}/claim",
            headers=_idem(f"key-rc-deny-{caller.subject}"),
        )
        _assert_error(result, 403, "Forbidden")

    # The queue entry grants no project access: PM covers c-1 only, PROJ_B is
    # c-2 and still unassigned → direct read 403 with no project data.
    set_caller(PM_CALLER)
    direct = call("GET", f"{BASE}/customerProject/{PROJ_B_ID}")
    _assert_error(direct, 403, "Forbidden")
    assert "Globex" not in json.dumps(direct.body)


def test_router__owning_pm_allowed_non_owner_denied_via_helper_sub_entity(
    _real_cedar_router: RealCedarPolicyClient,
) -> None:
    """m-3425 end to end: the real helper sends the inline ``User`` entity with
    ``roles`` AND ``sub`` — the owning PM's ``manageProjectAssignment`` on the
    project they own is allowed and the non-owner's transfer is 403 (owner
    unchanged, no event); the helper's entity carries ``sub == subject``."""
    _set_project_owner(PROJ_A_ID, PM_CALLER.subject)
    set_caller(PM_CALLER)
    # Owner: transfer to another covering PM is allowed by Cedar + coverage.
    allowed = call(
        "POST",
        f"{BASE}/customerProject/{PROJ_A_ID}/transfer",
        headers=_idem("key-rc-owner-transfer"),
        json_body={"targetOwner": PM_SECOND_SUB},
    )
    assert allowed.status == 200, allowed.body
    assert allowed.body["ownerUserId"] == PM_SECOND_SUB

    # Non-owner PM (covers c-1 but not the owner) is denied 403.
    set_caller(PM_CALLER)
    denied = call(
        "POST",
        f"{BASE}/customerProject/{PROJ_A_ID}/transfer",
        headers=_idem("key-rc-non-owner"),
        json_body={"targetOwner": PM_CALLER.subject},
    )
    _assert_error(denied, 403, "Forbidden")
    owner = call("GET", f"{BASE}/customerProject/{PROJ_A_ID}").body["ownerUserId"]
    assert owner == PM_SECOND_SUB, "the owner is unchanged on a 403"

    # No assignment event for the denied transfer; one for the allowed one.
    assignment_events = [
        envelope
        for envelope in _published()
        if str(envelope.get("type", "")).endswith(
            "CustomerProjectAssignmentChangeEvent"
        )
    ]
    assert len(assignment_events) == 1

    # The helper's inline entity carries roles AND sub == caller.subject.
    pm_calls = [
        entry
        for entry in _real_cedar_router.calls
        if entry["principal"]["entityId"] == PM_CALLER.subject
        and entry["action"]["actionId"] == "manageProjectAssignment"
    ]
    assert pm_calls, "the owning-PM decision went through the helper"
    entities = pm_calls[0]["entities"]
    assert entities is not None and len(entities) == 1
    attrs = entities[0]["attributes"]
    assert attrs["sub"] == {"string": PM_CALLER.subject}
    assert {item["string"] for item in attrs["roles"]["set"]} >= {
        "customerProjectManager"
    }
    # Client principals send no inline entity (m-3425).
    set_caller(PM_M2M_CALLER)
    client_denied = call("GET", f"{BASE}/myFollowUps")
    _assert_error(client_denied, 403, "Forbidden")


def _published() -> list[dict[str, Any]]:
    from project_management_wsgi import published_envelopes

    return published_envelopes()


def test_router__pgm_oversight_in_scope_vs_out_of_scope_and_revocation() -> None:
    """PGM in-scope read/assign allowed, out-of-scope 403; unassignment revokes
    oversight on the NEXT decision (the supervision row is removed between two
    requests — no redeployment)."""
    _seed_pgm_supervision()
    _set_project_owner(PROJ_A_ID, PM_CALLER.subject)
    set_caller(PGM_CALLER)
    # In scope: pm-contract-sub is supervised and its c-1 coverage unions into
    # assignedCustomers → read + assign allowed.
    read = call("GET", f"{BASE}/customerProject/{PROJ_A_ID}")
    assert read.status == 200, read.body
    assign = call(
        "POST",
        f"{BASE}/customerProject/{PROJ_A_ID}/assign",
        headers=_idem("key-rc-pgm-assign"),
        json_body={"targetOwner": PM_SECOND_SUB},
    )
    assert assign.status == 200, assign.body
    assert assign.body["ownerUserId"] == PM_SECOND_SUB

    # The new owner (pm-second) is NOT supervised → the next ownership decision
    # is 403 and the out-of-scope c-2 project is 403.
    after = call(
        "POST",
        f"{BASE}/customerProject/{PROJ_A_ID}/transfer",
        headers=_idem("key-rc-pgm-after"),
        json_body={"targetOwner": PM_CALLER.subject},
    )
    _assert_error(after, 403, "Forbidden")
    set_caller(PGM_CALLER)
    out_of_scope = call("GET", f"{BASE}/customerProject/{PROJ_B_ID}")
    _assert_error(out_of_scope, 403, "Forbidden")
    assert "Globex" not in json.dumps(out_of_scope.body)

    # Unassignment revokes oversight on the very next decision: remove the
    # supervision row, re-owner PROJ_A to the formerly supervised PM, and read
    # again → 403.
    dsql().tables["identity_program_assignment"] = []
    _set_project_owner(PROJ_A_ID, PM_CALLER.subject)
    set_caller(PGM_CALLER)
    revoked = call("GET", f"{BASE}/customerProject/{PROJ_A_ID}")
    _assert_error(revoked, 403, "Forbidden")
    assert "Acme" not in json.dumps(revoked.body)


def test_router__internal_read_only_reads_all_and_every_mutation_is_403() -> None:
    """Spec: 'Read-only user reads an unassigned customer's project' /
    'Read-only user cannot read the unassigned queue' / 'Read-only user cannot
    mutate project data' / 'Read-only role does not extend to command endpoints
    by inheritance'."""
    set_caller(INTERNAL_READ_ONLY_CALLER)
    # Read any customer's project (PROJ_B is c-2, unassigned) and the overdue
    # read-all collection.
    assert call("GET", f"{BASE}/customerProject/{PROJ_B_ID}").status == 200
    assert call("GET", f"{BASE}/overdueTask").status == 200
    assert call("GET", f"{BASE}/myFollowUps").status == 200
    # Queue read refused, no entries disclosed.
    queue = call("GET", f"{BASE}/unassignedQueue")
    _assert_error(queue, 403, "Forbidden")
    assert not isinstance(queue.body, list)

    # Every mutating command is refused 403 and changes nothing.
    mutations = [
        (
            "POST",
            f"{BASE}/customerProject/{PROJ_A_ID}/claim",
            None,
        ),
        (
            "POST",
            f"{BASE}/customerProject/{PROJ_A_ID}/assign",
            {"targetOwner": PM_SECOND_SUB},
        ),
        (
            "POST",
            f"{BASE}/customerProject/{PROJ_A_ID}/transfer",
            {"targetOwner": PM_SECOND_SUB},
        ),
        (
            "POST",
            f"{BASE}/customerProject/{PROJ_A_ID}/readyForExecution",
            None,
        ),
        (
            "PATCH",
            f"{BASE}/customerProject/{PROJ_A_ID}",
            {"name": "Hijack"},
        ),
        (
            "POST",
            f"{BASE}/projectAssignmentRule",
            {"priority": 9, "customerExternalId": "c-1", "targetUserId": PM_SECOND_SUB},
        ),
        (
            "POST",
            f"{BASE}/projectChecklistTemplate",
            {"kind": "handoff", "name": "H", "items": [{"label": "X"}]},
        ),
        ("POST", f"{BASE}/projectTask/{TASK_1_ID}/recall", None),
        (
            "POST",
            f"{BASE}/projectTask/{TASK_1_ID}/bypass",
            {"reason": "no"},
        ),
        (
            "POST",
            f"{BASE}/projectTask/{TASK_1_ID}/transfer",
            {"targetOwner": PM_SECOND_SUB},
        ),
    ]
    for index, (method, path, body) in enumerate(mutations):
        result = call(
            method,
            path,
            headers=_idem(f"key-rc-ro-{index}"),
            json_body=body,
            content_type=(
                "application/merge-patch+json"
                if method == "PATCH"
                else "application/json"
            ),
        )
        _assert_error(result, 403, "Forbidden")

    assert all(
        row.get("owner_user_id") is None
        for row in dsql().tables["project_customer_project"]
    ), "no ownership change by the read-only caller"
    assert dsql().tables.get("project_assignment_rule", []) == []
    assert dsql().tables.get("project_checklist_template", []) == []


def test_router__template_maintenance_and_rule_scope_with_real_cedar() -> None:
    """Template CRUD allowed for admin + programManager only; rule maintenance
    scoped for a programManager (in-scope 201, out-of-scope 403, no audit row)
    and refused for customerProjectManager / internalReadOnly."""
    # Template: admin 201; PGM 201; PM 403; read-only 403.
    admin_tpl = call(
        "POST",
        f"{BASE}/projectChecklistTemplate",
        headers=_idem("key-rc-tpl-admin"),
        json_body={
            "kind": "handoff",
            "name": "Admin handoff",
            "items": [{"label": "A"}],
        },
    )
    assert admin_tpl.status == 201, admin_tpl.body
    set_caller(PGM_CALLER)
    pgm_tpl = call(
        "POST",
        f"{BASE}/projectChecklistTemplate",
        headers=_idem("key-rc-tpl-pgm"),
        json_body={"kind": "handoff", "name": "PGM handoff", "items": [{"label": "B"}]},
    )
    assert pgm_tpl.status == 201, pgm_tpl.body
    for caller, key in ((PM_CALLER, "pm"), (INTERNAL_READ_ONLY_CALLER, "ro")):
        set_caller(caller)
        denied = call(
            "POST",
            f"{BASE}/projectChecklistTemplate",
            headers=_idem(f"key-rc-tpl-{key}"),
            json_body={"kind": "handoff", "name": "Nope", "items": [{"label": "X"}]},
        )
        _assert_error(denied, 403, "Forbidden")

    # Rule maintenance: PGM in-scope (c-1 supervised + pm-1 supervised target).
    _seed_pgm_supervision()
    set_caller(PGM_CALLER)
    in_scope = call(
        "POST",
        f"{BASE}/projectAssignmentRule",
        headers=_idem("key-rc-rule-in-scope"),
        json_body={
            "priority": 1,
            "customerExternalId": "c-1",
            "targetUserId": PM_CALLER.subject,
        },
    )
    assert in_scope.status == 201, in_scope.body
    # Out-of-scope customer (c-2) and unsupervised target (pm-second) → 403.
    for index, body in enumerate(
        (
            {
                "priority": 2,
                "customerExternalId": "c-2",
                "targetUserId": PM_CALLER.subject,
            },
            {"priority": 3, "customerExternalId": "c-1", "targetUserId": PM_SECOND_SUB},
        )
    ):
        set_caller(PGM_CALLER)
        denied = call(
            "POST",
            f"{BASE}/projectAssignmentRule",
            headers=_idem(f"key-rc-rule-out-{index}"),
            json_body=body,
        )
        _assert_error(denied, 403, "Forbidden")
    # PM and read-only cannot maintain rules at all.
    for caller, key in ((PM_CALLER, "pm"), (INTERNAL_READ_ONLY_CALLER, "ro")):
        set_caller(caller)
        denied = call(
            "POST",
            f"{BASE}/projectAssignmentRule",
            headers=_idem(f"key-rc-rule-deny-{key}"),
            json_body={
                "priority": 4,
                "customerExternalId": "c-1",
                "targetUserId": PM_CALLER.subject,
            },
        )
        _assert_error(denied, 403, "Forbidden")

    rules = dsql().tables.get("project_assignment_rule", [])
    assert len(rules) == 1, "only the in-scope rule was stored"
    audit_actions = [
        row.get("action")
        for row in dsql().tables.get("identity_audit_entry", [])
        if row.get("action") == "rule.create"
    ]
    assert len(audit_actions) == 1, "rejected rule creates wrote no audit row"


def test_router__my_followups_role_free_and_client_refused_with_real_cedar() -> None:
    """m-3426 (b): every signed-in User (role-less, orderOperations,
    integrationEngineer, internalReadOnly) reads only their own follow-ups
    (200 projects+tasks, no checklistItems); an M2M Client is 403 on
    myFollowUps and on the delivered collections."""
    for caller in (
        NO_ROLE_CALLER,
        ORDER_OPERATIONS_CALLER,
        INTEGRATION_ENGINEER_CALLER,
        INTERNAL_READ_ONLY_CALLER,
    ):
        set_caller(caller)
        result = call("GET", f"{BASE}/myFollowUps")
        assert result.status == 200, (caller.subject, result.body)
        assert set(result.body) == {"projects", "tasks"}
        assert "checklistItems" not in json.dumps(result.body)

    set_caller(PM_M2M_CALLER)
    m2m_followups = call("GET", f"{BASE}/myFollowUps")
    _assert_error(m2m_followups, 403, "Forbidden")
    m2m_read = call("GET", f"{BASE}/customerProject")
    _assert_error(m2m_read, 403, "Forbidden")
    m2m_queue = call("GET", f"{BASE}/unassignedQueue")
    _assert_error(m2m_queue, 403, "Forbidden")
    # Client principals send no inline entity to the policy helper.
    client_calls = [
        entry
        for entry in deps.get_vp_client().calls
        if entry["principal"]["entityType"] == "Client"
    ]
    assert client_calls
    assert all(entry["entities"] is None for entry in client_calls)


def test_router__closed_project_guard_after_cedar_unauthorized_learns_nothing(
    _real_cedar_router: RealCedarPolicyClient,
) -> None:
    """The closed-project 409 is returned after Cedar: an unauthorized caller
    gets the ordinary 403 (never the named closed state); the owner gets the
    guarded 409 ``ProjectClosed``."""
    _set_project_owner(PROJ_A_ID, PM_CALLER.subject)
    for row in dsql().tables["project_customer_project"]:
        if str(row["id"]) == str(PROJ_A_ID):
            row["state"] = "closed"

    # Non-owner (covers c-1 but not the owner) → 403 from Cedar, not 409.
    set_caller(
        Caller(kind="user", subject=PM_SECOND_SUB, roles=("customerProjectManager",))
    )
    denied = call(
        "POST",
        f"{BASE}/customerProject/{PROJ_A_ID}/transfer",
        headers=_idem("key-rc-closed-non-owner"),
        json_body={"targetOwner": PM_CALLER.subject},
    )
    _assert_error(denied, 403, "Forbidden")
    assert "closed" not in json.dumps(denied.body).lower()

    # Owner → 409 ProjectClosed (the uniform guard after Cedar).
    set_caller(PM_CALLER)
    guarded = call(
        "POST",
        f"{BASE}/customerProject/{PROJ_A_ID}/transfer",
        headers=_idem("key-rc-closed-owner"),
        json_body={"targetOwner": PM_SECOND_SUB},
    )
    _assert_error(guarded, 409, "ProjectClosed")


# ---------------------------------------------------------------------------
# Review fix round 1 (CR-1..CR-4, CR-8, SEC-01..SEC-03) — real-Cedar router
# tests (CR-9 / m-4523): the merged rule scope retarget, the checklist/item
# collection scoping, the PGM supervised-union and read-only collection reads,
# the overdueTask customerProjectId filter/scope and the dangling checklist
# item 404 — all through the real Cedar policy set via the real policy helper.
# ---------------------------------------------------------------------------

_RC_CHECKLIST_A_ID = "d1000000-0000-4000-8000-000000000001"
_RC_CHECKLIST_B_ID = "d1000000-0000-4000-8000-000000000002"
_RC_CHECKLIST_ITEM_A_ID = "d1000000-0000-4000-8000-000000000011"
_RC_CHECKLIST_ITEM_B_ID = "d1000000-0000-4000-8000-000000000012"
_RC_ACCEPTANCE_A_ID = "d1000000-0000-4000-8000-000000000021"
_RC_ACCEPTANCE_B_ID = "d1000000-0000-4000-8000-000000000022"
_RC_DANGLING_ITEM_ID = "d1000000-0000-4000-8000-000000000031"
_RC_MISSING_CHECKLIST_ID = "d1000000-0000-4000-8000-000000000099"
_RC_OVERDUE_A1_ID = "d1000000-0000-4000-8000-000000000501"
_RC_OVERDUE_A2_ID = "d1000000-0000-4000-8000-000000000502"
_RC_OVERDUE_B1_ID = "d1000000-0000-4000-8000-000000000503"


def _seed_rc_checklists_items_and_acceptances() -> None:
    """Seed one checklist, one item and one acceptance for PROJ_A (c-1) and
    PROJ_B (c-2) — the rows the collection-scoping legs read."""
    dsql().seed(
        "project_checklist",
        [
            {
                "id": _RC_CHECKLIST_A_ID,
                "customer_project_id": PROJ_A_ID,
                "kind": "handoff",
                "template_id": None,
                "created_at": "2026-12-06T18:00:00+00:00",
            },
            {
                "id": _RC_CHECKLIST_B_ID,
                "customer_project_id": PROJ_B_ID,
                "kind": "handoff",
                "template_id": None,
                "created_at": "2026-12-06T18:00:00+00:00",
            },
        ],
    )
    dsql().seed(
        "project_checklist_item",
        [
            {
                "id": _RC_CHECKLIST_ITEM_A_ID,
                "project_checklist_id": _RC_CHECKLIST_A_ID,
                "template_item_id": None,
                "item_key": None,
                "label": "Acme handoff item",
                "mandatory": True,
                "state": "open",
                "assigned_to_user_id": None,
                "completed_by_user_id": None,
                "completed_at": None,
                "created_at": "2026-12-06T18:00:00+00:00",
            },
            {
                "id": _RC_CHECKLIST_ITEM_B_ID,
                "project_checklist_id": _RC_CHECKLIST_B_ID,
                "template_item_id": None,
                "item_key": None,
                "label": "Globex secret label",
                "mandatory": True,
                "state": "open",
                "assigned_to_user_id": None,
                "completed_by_user_id": None,
                "completed_at": None,
                "created_at": "2026-12-06T18:00:00+00:00",
            },
        ],
    )
    dsql().seed(
        "project_customer_acceptance",
        [
            {
                "id": _RC_ACCEPTANCE_A_ID,
                "customer_project_id": PROJ_A_ID,
                "accepted_by_user_id": PM_CALLER.subject,
                "accepted_at": "2026-12-06T18:00:00+00:00",
                "evidence_reference": "ev-a",
            },
            {
                "id": _RC_ACCEPTANCE_B_ID,
                "customer_project_id": PROJ_B_ID,
                "accepted_by_user_id": "pm-2",
                "accepted_at": "2026-12-06T18:00:00+00:00",
                "evidence_reference": "ev-b",
            },
        ],
    )


def _seed_rc_overdue_tasks() -> None:
    """Three overdue open tasks: two on PROJ_A (c-1) and one on PROJ_B (c-2),
    ordered by due date (-3d, -2d, -1d)."""
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    rows = [
        (_RC_OVERDUE_A1_ID, PROJ_A_ID, PM_CALLER.subject, now - timedelta(days=3)),
        (_RC_OVERDUE_A2_ID, PROJ_A_ID, PM_CALLER.subject, now - timedelta(days=1)),
        (_RC_OVERDUE_B1_ID, PROJ_B_ID, PM_SECOND_SUB, now - timedelta(days=2)),
    ]
    dsql().seed(
        "project_task",
        [
            {
                "id": task_id,
                "customer_project_id": project_id,
                "site_id": None,
                "title": f"Overdue {task_id}",
                "description": None,
                "owner": owner,
                "status": "open",
                "due_date": due,
                "transitions": [],
                "created_by": ADMIN_CALLER.subject,
                "created_at": "2026-12-06T18:00:00+00:00",
                "updated_at": "2026-12-06T18:00:00+00:00",
            }
            for task_id, project_id, owner, due in rows
        ],
    )


def test_router__assignment_rule_patch_reauthorizes_merged_scope_with_real_cedar() -> (
    None
):
    """CR-1 / m-4515: PATCH /projectAssignmentRule re-authorizes the **merged**
    customerExternalId/targetUserId against the PGM scope, not only the
    pre-patch row — retargeting an in-scope rule to an out-of-scope customer
    or an unsupervised PM is 403, the row is unchanged and no ``rule.update``
    audit row is written; an in-scope PATCH is 200 with one audit row; empty
    merged values are 400 InvalidInput before any write."""
    _seed_pgm_supervision()  # pgm supervises pm-contract-sub (c-1 only)
    set_caller(PGM_CALLER)
    created = call(
        "POST",
        f"{BASE}/projectAssignmentRule",
        headers=_idem("key-rc-rule-patch-create"),
        json_body={
            "priority": 21,
            "customerExternalId": "c-1",
            "targetUserId": PM_CALLER.subject,
        },
    )
    assert created.status == 201, created.body
    rule_id = created.body["id"]
    before = [dict(row) for row in dsql().tables["project_assignment_rule"]]

    def rule_update_audits() -> list[dict[str, Any]]:
        return [
            row
            for row in dsql().tables.get("identity_audit_entry", [])
            if row.get("action") == "rule.update"
        ]

    audits_before = rule_update_audits()

    # Retarget to an out-of-scope customer (c-2) → 403 before any write.
    out_customer = call(
        "PATCH",
        f"{BASE}/projectAssignmentRule/{rule_id}",
        headers=_idem("key-rc-rule-patch-out-customer"),
        json_body={"customerExternalId": "c-2"},
        content_type="application/merge-patch+json",
    )
    _assert_error(out_customer, 403, "Forbidden")
    # Retarget to an unsupervised PM (pm-second) → 403 before any write.
    out_target = call(
        "PATCH",
        f"{BASE}/projectAssignmentRule/{rule_id}",
        headers=_idem("key-rc-rule-patch-out-target"),
        json_body={"targetUserId": PM_SECOND_SUB},
        content_type="application/merge-patch+json",
    )
    _assert_error(out_target, 403, "Forbidden")
    assert [dict(row) for row in dsql().tables["project_assignment_rule"]] == before, (
        "the rule row is unchanged on a 403"
    )
    assert rule_update_audits() == audits_before

    # Empty merged value → 400 InvalidInput, unchanged, no audit row.
    empty = call(
        "PATCH",
        f"{BASE}/projectAssignmentRule/{rule_id}",
        headers=_idem("key-rc-rule-patch-empty"),
        json_body={"targetUserId": "  "},
        content_type="application/merge-patch+json",
    )
    _assert_error(empty, 400, "InvalidInput")
    assert [dict(row) for row in dsql().tables["project_assignment_rule"]] == before
    assert rule_update_audits() == audits_before

    # In-scope PATCH (merged values stay c-1 -> supervised pm-contract-sub).
    in_scope = call(
        "PATCH",
        f"{BASE}/projectAssignmentRule/{rule_id}",
        headers=_idem("key-rc-rule-patch-in-scope"),
        json_body={"priority": 22, "active": False},
        content_type="application/merge-patch+json",
    )
    assert in_scope.status == 200, in_scope.body
    assert in_scope.body["priority"] == 22
    assert in_scope.body["active"] is False
    assert in_scope.body["customerExternalId"] == "c-1"
    assert in_scope.body["targetUserId"] == PM_CALLER.subject
    updates = rule_update_audits()
    assert len(updates) == 1
    assert updates[0]["target"] == rule_id

    # A PM (customerProjectManager) cannot patch rules at all (403, unchanged).
    set_caller(PM_CALLER)
    pm_denied = call(
        "PATCH",
        f"{BASE}/projectAssignmentRule/{rule_id}",
        headers=_idem("key-rc-rule-patch-pm"),
        json_body={"priority": 23},
        content_type="application/merge-patch+json",
    )
    _assert_error(pm_denied, 403, "Forbidden")
    assert rule_update_audits() == updates


def test_router__checklist_collections_are_pm_and_pgm_scoped_with_real_cedar() -> None:
    """SEC-01 / CR-2 / m-4511 / m-4516: GET /projectChecklist and
    GET /projectChecklistItem are customer-scoped through each checklist's
    project with real Cedar — PM unfiltered/filtered shows only c-1, foreign
    project/checklist filter is 403 with no data, a PGM sees the supervised
    union, and admin stays unfiltered."""
    _seed_rc_checklists_items_and_acceptances()

    set_caller(PM_CALLER)
    pm_checklists = call("GET", f"{BASE}/projectChecklist")
    assert pm_checklists.status == 200, pm_checklists.body
    assert [row["id"] for row in pm_checklists.body] == [_RC_CHECKLIST_A_ID]
    assert "Globex" not in json.dumps(pm_checklists.body)
    pm_own = call("GET", f"{BASE}/projectChecklist?customerProjectId={PROJ_A_ID}")
    assert pm_own.status == 200
    assert [row["id"] for row in pm_own.body] == [_RC_CHECKLIST_A_ID]
    pm_foreign = call("GET", f"{BASE}/projectChecklist?customerProjectId={PROJ_B_ID}")
    _assert_error(pm_foreign, 403, "Forbidden")
    assert _RC_CHECKLIST_B_ID not in json.dumps(pm_foreign.body)

    pm_items = call("GET", f"{BASE}/projectChecklistItem")
    assert pm_items.status == 200, pm_items.body
    assert [row["id"] for row in pm_items.body] == [_RC_CHECKLIST_ITEM_A_ID]
    assert "Globex secret label" not in json.dumps(pm_items.body)
    pm_items_own = call(
        "GET", f"{BASE}/projectChecklistItem?projectChecklistId={_RC_CHECKLIST_A_ID}"
    )
    assert pm_items_own.status == 200
    assert [row["id"] for row in pm_items_own.body] == [_RC_CHECKLIST_ITEM_A_ID]
    pm_items_foreign = call(
        "GET", f"{BASE}/projectChecklistItem?projectChecklistId={_RC_CHECKLIST_B_ID}"
    )
    _assert_error(pm_items_foreign, 403, "Forbidden")
    assert "Globex secret label" not in json.dumps(pm_items_foreign.body)

    # PGM supervising pm-second (covers c-1 and c-2) sees the supervised union.
    dsql().seed(
        "identity_program_assignment",
        [
            {
                "id": "e1000000-0000-4000-8000-000000000002",
                "program_manager_user_id": PGM_SUB,
                "project_manager_user_id": PM_SECOND_SUB,
            }
        ],
    )
    set_caller(PGM_CALLER)
    pgm_checklists = call("GET", f"{BASE}/projectChecklist")
    assert pgm_checklists.status == 200, pgm_checklists.body
    assert {row["id"] for row in pgm_checklists.body} == {
        _RC_CHECKLIST_A_ID,
        _RC_CHECKLIST_B_ID,
    }
    pgm_foreign = call("GET", f"{BASE}/projectChecklist?customerProjectId={PROJ_B_ID}")
    assert pgm_foreign.status == 200
    assert [row["id"] for row in pgm_foreign.body] == [_RC_CHECKLIST_B_ID]
    pgm_items = call("GET", f"{BASE}/projectChecklistItem")
    assert pgm_items.status == 200
    assert {row["id"] for row in pgm_items.body} == {
        _RC_CHECKLIST_ITEM_A_ID,
        _RC_CHECKLIST_ITEM_B_ID,
    }
    pgm_items_b = call(
        "GET", f"{BASE}/projectChecklistItem?projectChecklistId={_RC_CHECKLIST_B_ID}"
    )
    assert pgm_items_b.status == 200
    assert [row["id"] for row in pgm_items_b.body] == [_RC_CHECKLIST_ITEM_B_ID]

    # Admin remains unfiltered.
    set_caller(ADMIN_CALLER)
    admin_checklists = call("GET", f"{BASE}/projectChecklist")
    assert admin_checklists.status == 200
    assert {row["id"] for row in admin_checklists.body} == {
        _RC_CHECKLIST_A_ID,
        _RC_CHECKLIST_B_ID,
    }
    admin_items = call("GET", f"{BASE}/projectChecklistItem")
    assert {row["id"] for row in admin_items.body} == {
        _RC_CHECKLIST_ITEM_A_ID,
        _RC_CHECKLIST_ITEM_B_ID,
    }


def test_router__pgm_and_read_only_collections_resolve_the_supervised_union_with_real_cedar() -> (
    None
):
    """SEC-03 / CR-3 / m-4512 / m-4517: with real Cedar the PGM's collection
    reads (/customerProject, /projectSite, /projectTask, /projectChecklist,
    /projectAcceptance) resolve the supervised union — in-scope rows visible,
    out-of-scope filters 403, a wider union shows both customers, unassignment
    revokes on the next decision — and the internalReadOnly collections return
    all customers' rows (the read-any permit)."""
    _seed_rc_checklists_items_and_acceptances()
    _seed_pgm_supervision(PM_CALLER.subject)  # c-1 only
    set_caller(PGM_CALLER)

    pgm_projects = call("GET", f"{BASE}/customerProject")
    assert pgm_projects.status == 200, pgm_projects.body
    assert [row["id"] for row in pgm_projects.body] == [str(PROJ_A_ID)]
    assert "Globex" not in json.dumps(pgm_projects.body)
    pgm_sites = call("GET", f"{BASE}/projectSite")
    assert pgm_sites.status == 200
    assert {row["customerProjectId"] for row in pgm_sites.body} == {str(PROJ_A_ID)}
    pgm_tasks = call("GET", f"{BASE}/projectTask")
    assert pgm_tasks.status == 200
    assert {row["customerProjectId"] for row in pgm_tasks.body} == {str(PROJ_A_ID)}
    pgm_checklists = call("GET", f"{BASE}/projectChecklist")
    assert [row["id"] for row in pgm_checklists.body] == [_RC_CHECKLIST_A_ID]
    pgm_acceptances = call("GET", f"{BASE}/projectAcceptance")
    assert [row["id"] for row in pgm_acceptances.body] == [_RC_ACCEPTANCE_A_ID]

    for path in (
        f"{BASE}/customerProject?customerExternalId=c-2",
        f"{BASE}/projectSite?customerProjectId={PROJ_B_ID}",
        f"{BASE}/projectTask?customerProjectId={PROJ_B_ID}",
        f"{BASE}/projectChecklist?customerProjectId={PROJ_B_ID}",
        f"{BASE}/projectAcceptance?customerProjectId={PROJ_B_ID}",
    ):
        refused = call("GET", path)
        _assert_error(refused, 403, "Forbidden")
        assert "Globex" not in json.dumps(refused.body), path

    # Widen the union: supervise pm-second (covers c-1 and c-2).
    dsql().tables["identity_program_assignment"] = [
        {
            "id": "e1000000-0000-4000-8000-000000000002",
            "program_manager_user_id": PGM_SUB,
            "project_manager_user_id": PM_SECOND_SUB,
        }
    ]
    both_projects = call("GET", f"{BASE}/customerProject")
    assert {row["id"] for row in both_projects.body} == {
        str(PROJ_A_ID),
        str(PROJ_B_ID),
    }
    both_sites = call("GET", f"{BASE}/projectSite?customerProjectId={PROJ_B_ID}")
    assert both_sites.status == 200
    assert {row["customerProjectId"] for row in both_sites.body} == {str(PROJ_B_ID)}
    both_tasks = call("GET", f"{BASE}/projectTask?customerProjectId={PROJ_B_ID}")
    assert both_tasks.status == 200
    assert {row["customerProjectId"] for row in both_tasks.body} == {str(PROJ_B_ID)}
    both_checklists = call(
        "GET", f"{BASE}/projectChecklist?customerProjectId={PROJ_B_ID}"
    )
    assert both_checklists.status == 200
    assert [row["id"] for row in both_checklists.body] == [_RC_CHECKLIST_B_ID]
    both_acceptances = call(
        "GET", f"{BASE}/projectAcceptance?customerProjectId={PROJ_B_ID}"
    )
    assert both_acceptances.status == 200
    assert [row["id"] for row in both_acceptances.body] == [_RC_ACCEPTANCE_B_ID]
    filtered_customer = call("GET", f"{BASE}/customerProject?customerExternalId=c-2")
    assert filtered_customer.status == 200
    assert [row["id"] for row in filtered_customer.body] == [str(PROJ_B_ID)]

    # Unassignment revokes oversight on the next decision.
    dsql().tables["identity_program_assignment"] = []
    revoked_projects = call("GET", f"{BASE}/customerProject")
    assert revoked_projects.status == 200
    assert revoked_projects.body == []
    revoked_sites = call("GET", f"{BASE}/projectSite")
    assert revoked_sites.status == 200
    assert revoked_sites.body == []
    revoked_acceptance_filter = call(
        "GET", f"{BASE}/projectAcceptance?customerProjectId={PROJ_A_ID}"
    )
    _assert_error(revoked_acceptance_filter, 403, "Forbidden")

    # internalReadOnly: read-any collections return every customer's rows.
    set_caller(INTERNAL_READ_ONLY_CALLER)
    ro_projects = call("GET", f"{BASE}/customerProject")
    assert ro_projects.status == 200, ro_projects.body
    assert {row["id"] for row in ro_projects.body} == {
        str(PROJ_A_ID),
        str(PROJ_B_ID),
    }
    ro_sites = call("GET", f"{BASE}/projectSite")
    assert ro_sites.status == 200
    assert {row["customerProjectId"] for row in ro_sites.body} == {
        str(PROJ_A_ID),
        str(PROJ_B_ID),
    }
    ro_tasks = call("GET", f"{BASE}/projectTask")
    assert ro_tasks.status == 200
    assert {row["customerProjectId"] for row in ro_tasks.body} == {
        str(PROJ_A_ID),
        str(PROJ_B_ID),
    }
    ro_checklists = call("GET", f"{BASE}/projectChecklist")
    assert ro_checklists.status == 200
    assert {row["id"] for row in ro_checklists.body} == {
        _RC_CHECKLIST_A_ID,
        _RC_CHECKLIST_B_ID,
    }
    ro_acceptances = call("GET", f"{BASE}/projectAcceptance")
    assert ro_acceptances.status == 200
    assert {row["id"] for row in ro_acceptances.body} == {
        _RC_ACCEPTANCE_A_ID,
        _RC_ACCEPTANCE_B_ID,
    }
    ro_filtered = call("GET", f"{BASE}/projectAcceptance?customerProjectId={PROJ_A_ID}")
    assert ro_filtered.status == 200
    assert [row["id"] for row in ro_filtered.body] == [_RC_ACCEPTANCE_A_ID]


def test_router__overdue_task_filter_and_role_scope_with_real_cedar() -> None:
    """CR-4 / m-4518: GET /overdueTask applies the contract customerProjectId
    filter composed with the role scope: only the requested project's rows,
    honest SQL paging headers/count, PM scope to owned projects, PGM scope to
    supervised PMs' owned projects, out-of-scope filters 403 with no data, and
    the read-only role reads all."""
    _seed_rc_overdue_tasks()
    _set_project_owner(PROJ_A_ID, PM_CALLER.subject)
    _set_project_owner(PROJ_B_ID, PM_SECOND_SUB)

    # Admin: unfiltered paging + filtered read.
    admin_page = call("GET", f"{BASE}/overdueTask?limit=2")
    assert admin_page.status == 200, admin_page.body
    assert admin_page.headers["x-total-count"] == "3"
    assert admin_page.headers["x-result-count"] == "2"
    assert [entry["id"] for entry in admin_page.body] == [
        _RC_OVERDUE_A1_ID,
        _RC_OVERDUE_B1_ID,
    ]
    admin_filtered = call("GET", f"{BASE}/overdueTask?customerProjectId={PROJ_B_ID}")
    assert admin_filtered.status == 200, admin_filtered.body
    assert [entry["id"] for entry in admin_filtered.body] == [_RC_OVERDUE_B1_ID]
    assert admin_filtered.headers["x-total-count"] == "1"
    assert admin_filtered.headers["x-result-count"] == "1"

    # PM owning PROJ_A only: unfiltered scoped; out-of-scope filter 403.
    set_caller(PM_CALLER)
    pm_scoped = call("GET", f"{BASE}/overdueTask")
    assert pm_scoped.status == 200, pm_scoped.body
    assert {entry["id"] for entry in pm_scoped.body} == {
        _RC_OVERDUE_A1_ID,
        _RC_OVERDUE_A2_ID,
    }
    assert pm_scoped.headers["x-total-count"] == "2"
    pm_refused = call("GET", f"{BASE}/overdueTask?customerProjectId={PROJ_B_ID}")
    _assert_error(pm_refused, 403, "Forbidden")
    assert _RC_OVERDUE_B1_ID not in json.dumps(pm_refused.body)
    pm_in_scope = call("GET", f"{BASE}/overdueTask?customerProjectId={PROJ_A_ID}")
    assert pm_in_scope.status == 200
    assert {entry["id"] for entry in pm_in_scope.body} == {
        _RC_OVERDUE_A1_ID,
        _RC_OVERDUE_A2_ID,
    }

    # PGM supervising pm-contract-sub (owns PROJ_A only): same scope.
    _seed_pgm_supervision(PM_CALLER.subject)
    set_caller(PGM_CALLER)
    pgm_scoped = call("GET", f"{BASE}/overdueTask")
    assert pgm_scoped.status == 200, pgm_scoped.body
    assert {entry["id"] for entry in pgm_scoped.body} == {
        _RC_OVERDUE_A1_ID,
        _RC_OVERDUE_A2_ID,
    }
    pgm_refused = call("GET", f"{BASE}/overdueTask?customerProjectId={PROJ_B_ID}")
    _assert_error(pgm_refused, 403, "Forbidden")
    assert _RC_OVERDUE_B1_ID not in json.dumps(pgm_refused.body)

    # internalReadOnly sees all overdue tasks and may filter any project.
    set_caller(INTERNAL_READ_ONLY_CALLER)
    ro_all = call("GET", f"{BASE}/overdueTask")
    assert ro_all.status == 200
    assert {entry["id"] for entry in ro_all.body} == {
        _RC_OVERDUE_A1_ID,
        _RC_OVERDUE_A2_ID,
        _RC_OVERDUE_B1_ID,
    }
    assert ro_all.headers["x-total-count"] == "3"
    ro_filtered = call("GET", f"{BASE}/overdueTask?customerProjectId={PROJ_B_ID}")
    assert ro_filtered.status == 200
    assert [entry["id"] for entry in ro_filtered.body] == [_RC_OVERDUE_B1_ID]


def test_router__dangling_checklist_item_is_404_with_real_cedar() -> None:
    """SEC-02 / CR-7 / m-4513 / m-4521: an item row whose parent checklist row
    is missing is refused 404 (fail closed) for both a read-any role and a PM —
    never returned 200 without resolving and authorizing its project."""
    dsql().seed(
        "project_checklist_item",
        [
            {
                "id": _RC_DANGLING_ITEM_ID,
                "project_checklist_id": _RC_MISSING_CHECKLIST_ID,
                "template_item_id": None,
                "item_key": None,
                "label": "Dangling item",
                "mandatory": True,
                "state": "open",
                "assigned_to_user_id": None,
                "completed_by_user_id": None,
                "completed_at": None,
                "created_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )
    for caller in (INTERNAL_READ_ONLY_CALLER, PM_CALLER):
        set_caller(caller)
        dangling = call("GET", f"{BASE}/projectChecklistItem/{_RC_DANGLING_ITEM_ID}")
        _assert_error(dangling, 404, "NotFound")
        assert _RC_MISSING_CHECKLIST_ID in dangling.body["message"]


# ---------------------------------------------------------------------------
# DEPLOY-09 (m-4662 / m-4680 LLD option A) — real-Cedar router test: claim on
# an owned row authorizes manageProjectAssignment on the role-only
# UnassignedQueue permit (no targetOwner context); the coverage guard then
# yields 400 InvalidTarget for non-covering PM/PGM/admin; non-queue roles and
# M2M clients are 403; the covering non-owner PM reaches 409 AlreadyClaimed.
# Assign/transfer keep the owner-based ProjectRecord pick (non-owner 403).
# ---------------------------------------------------------------------------

_PM2_OWNER_CALLER = Caller(
    kind="user", subject=PM_SECOND_SUB, roles=("customerProjectManager",)
)


def test_router__claim_on_owned_row_authorizes_unassigned_queue_with_real_cedar() -> (
    None
):
    """DEPLOY-09: a staggered/covering non-owner PM claiming an owned project
    authorizes manageProjectAssignment on UnassignedQueue (no targetOwner) and
    gets 409 AlreadyClaimed; non-covering PM/PGM/admin get 400 InvalidTarget;
    non-queue roles and M2M clients get 403; assign/transfer on an owned row
    still authorize on ProjectRecord with targetOwner = the current owner and
    a non-owner gets 403; the owner re-claim is 409. No refusal mutates the
    project, history or events."""
    _set_project_owner(PROJ_A_ID, PM_CALLER.subject)
    client = deps.get_vp_client()
    before_history = list(dsql().tables.get("project_assignment_history", []))
    before_events = len(_published())

    # 1. Covering non-owner PM claims the owned row -> 409 AlreadyClaimed.
    set_caller(_PM2_OWNER_CALLER)  # pm-second covers c-1 and c-2, not the owner
    denied = call(
        "POST",
        f"{BASE}/customerProject/{PROJ_A_ID}/claim",
        headers=_idem("key-rc-owned-claim-loser"),
    )
    _assert_error(denied, 409, "AlreadyClaimed")
    claim_calls = [
        entry
        for entry in client.calls
        if entry["principal"]["entityId"] == PM_SECOND_SUB
        and entry["action"]["actionId"] == "manageProjectAssignment"
    ]
    assert claim_calls, "the claim decision went through the helper"
    last_claim = claim_calls[-1]
    assert last_claim["resource"]["entityType"] == "UnassignedQueue"
    assert last_claim["resource"]["entityId"] == str(PROJ_A_ID)
    assert "targetOwner" not in last_claim["context"]
    assert last_claim["context"]["targetCustomer"]["string"] == "c-1"

    # 2. Non-covering PM claiming an owned project -> 400 InvalidTarget.
    _set_project_owner(PROJ_B_ID, PM_SECOND_SUB)
    set_caller(PM_CALLER)  # covers c-1 only; PROJ_B is c-2 and owned
    non_covering = call(
        "POST",
        f"{BASE}/customerProject/{PROJ_B_ID}/claim",
        headers=_idem("key-rc-owned-nc-pm"),
    )
    _assert_error(non_covering, 400, "InvalidTarget")

    # 3. PGM / admin not also an active covering PM -> 400 InvalidTarget.
    for caller, key in ((PGM_CALLER, "pgm"), (ADMIN_CALLER, "admin")):
        set_caller(caller)
        result = call(
            "POST",
            f"{BASE}/customerProject/{PROJ_A_ID}/claim",
            headers=_idem(f"key-rc-owned-nonpm-{key}"),
        )
        _assert_error(result, 400, "InvalidTarget")

    # 4. Non-queue roles and M2M clients -> 403 Forbidden.
    for caller, key in (
        (INTERNAL_READ_ONLY_CALLER, "ro"),
        (ORDER_OPERATIONS_CALLER, "ops"),
        (NO_ROLE_CALLER, "none"),
        (PM_M2M_CALLER, "m2m"),
    ):
        set_caller(caller)
        result = call(
            "POST",
            f"{BASE}/customerProject/{PROJ_A_ID}/claim",
            headers=_idem(f"key-rc-owned-deny-{key}"),
        )
        _assert_error(result, 403, "Forbidden")

    # 5. Assign/transfer on an owned row keep the owner-based ProjectRecord
    #    pick: a non-owner covering PM's transfer is 403 and the Cedar call
    #    carries ProjectRecord with targetOwner = the current owner.
    set_caller(_PM2_OWNER_CALLER)
    transfer = call(
        "POST",
        f"{BASE}/customerProject/{PROJ_A_ID}/transfer",
        headers=_idem("key-rc-owned-transfer-nonowner"),
        json_body={"targetOwner": PM_CALLER.subject},
    )
    _assert_error(transfer, 403, "Forbidden")
    transfer_calls = [
        entry
        for entry in client.calls
        if entry["principal"]["entityId"] == PM_SECOND_SUB
        and entry["resource"]["entityType"] == "ProjectRecord"
        and entry["resource"]["entityId"] == str(PROJ_A_ID)
    ]
    assert transfer_calls, "transfer must still authorize on ProjectRecord"
    assert transfer_calls[-1]["context"]["targetOwner"]["string"] == PM_CALLER.subject

    # 6. The owner re-claiming the owned row is still 409 AlreadyClaimed.
    set_caller(PM_CALLER)
    owner_reclaim = call(
        "POST",
        f"{BASE}/customerProject/{PROJ_A_ID}/claim",
        headers=_idem("key-rc-owned-owner-reclaim"),
    )
    _assert_error(owner_reclaim, 409, "AlreadyClaimed")

    # No refusal mutated the projects, history or events (admin reads both
    # projects so the assertions do not hit the PM's customer row-filter).
    set_caller(ADMIN_CALLER)
    assert (
        call("GET", f"{BASE}/customerProject/{PROJ_A_ID}").body["ownerUserId"]
        == PM_CALLER.subject
    )
    assert (
        call("GET", f"{BASE}/customerProject/{PROJ_B_ID}").body["ownerUserId"]
        == PM_SECOND_SUB
    )
    assert list(dsql().tables.get("project_assignment_history", [])) == before_history
    assert len(_published()) == before_events
