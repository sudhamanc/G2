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
        "resourceTypes: ['ProjectCollection', 'ProjectRecord', 'UnassignedQueue', 'MyFollowUps']",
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
