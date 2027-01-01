"""Shared test principals (verified callers) and the Cedar-like group policy
fake for the identity-access suite.

Self-tests for the policy fake live at the bottom of this module (the module
name does not match pytest's ``test_*.py`` default, so run them explicitly):
``uv run --directory services/identity-access pytest tests/identity_access_principals.py -q``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult

ADMIN = Caller(kind="user", subject="admin-sub", roles=("admin",))
PM = Caller(kind="user", subject="pm-sub", roles=("customerProjectManager",))
M2M = Caller(kind="client", subject="client-m2m", roles=())

#: A group administrator: a ``User`` with no admin role — group-admin
#: authority is data (``identity_user_group_admin``), never a token claim.
GROUP_ADMIN = Caller(kind="user", subject="group-admin-sub", roles=())

#: An authenticated user holding neither the admin role nor any group-admin
#: designation.
USER = Caller(kind="user", subject="user-sub", roles=())


class GroupPolicyClient:
    """Cedar-like policy fake for the user-group actions (add-user-groups).

    Mirrors the five additive Cedar permits in ``infra/lib/identity-stack.ts``
    so handler tests prove the context ``policy.authorize`` passes — the
    reserved keys ``administeredGroups`` (Cedar set) and ``targetGroup``
    (Cedar string):

    - ``admin`` role → ALLOW every action (the delivered ``adminFullAccess``);
    - ``manageUserGroup`` → no explicit permit: admin only;
    - ``manageGroupMembership`` → ``administeredGroups`` contains ``targetGroup``;
    - ``readUserGroup`` → collection when ``administeredGroups`` is non-empty,
      item when it contains ``targetGroup``;
    - ``searchDirectoryUsers`` → ``UserDirectory`` and non-empty
      ``administeredGroups``;
    - ``readUserGroupAuthority`` → ``UserGroupAuthority`` (any ``User``);
    - a ``Client`` principal holds no permit (``principal is User``);
    - anything else → ``IMPLICIT_DENY`` (Cedar is default-deny).

    ``outage=True`` raises a policy-service failure (the caller maps it to the
    fail-closed 503 ``PolicyServiceUnavailable``). ``decision`` scripts a raw
    result (for example ``"EXPLICIT_DENY"``) instead of evaluating; ``raises``
    raises a specific exception. Every call is recorded in ``calls``.
    """

    def __init__(
        self,
        *,
        decision: str | None = None,
        outage: bool = False,
        raises: Exception | None = None,
    ) -> None:
        self.decision = decision
        self.outage = outage
        self.raises = raises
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
        self.calls.append(
            {
                "policy_store_id": policy_store_id,
                "principal": principal,
                "action": action,
                "resource": resource,
                "context": context,
                "entities": entities,
            }
        )
        if self.raises is not None:
            raise self.raises
        if self.outage:
            raise RuntimeError("policy service unavailable (simulated outage)")
        if self.decision is not None:
            return IsAuthorizedResult(decision=self.decision)
        return IsAuthorizedResult(
            decision=self._decide(principal, action, resource, context, entities)
        )

    @staticmethod
    def _roles(entities: list[dict[str, Any]] | None) -> set[str]:
        if not entities:
            return set()
        attributes = entities[0].get("attributes", {})
        raw_roles = attributes.get("roles", {}).get("set", [])
        return {
            str(item["string"])
            for item in raw_roles
            if isinstance(item, Mapping) and item.get("string") is not None
        }

    @staticmethod
    def _cedar_string_set(value: Any) -> set[str]:
        """Read a Cedar set (``{"set": [{"string": …}]}``) or a plain list."""
        if isinstance(value, Mapping):
            raw = value.get("set", [])
            return {
                str(item["string"])
                for item in raw
                if isinstance(item, Mapping) and item.get("string") is not None
            }
        if isinstance(value, (list, tuple, set)):
            return {str(item) for item in value}
        return set()

    @staticmethod
    def _cedar_string(value: Any) -> str | None:
        """Read a Cedar string (``{"string": …}``) or a plain string."""
        if isinstance(value, Mapping):
            raw = value.get("string")
            return str(raw) if raw is not None else None
        if isinstance(value, str):
            return value
        return None

    def _decide(
        self,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> str:
        if principal.get("entityType") == "Client":
            return "IMPLICIT_DENY"
        if "admin" in self._roles(entities):
            return "ALLOW"
        action_id = action.get("actionId")
        resource_type = resource.get("entityType")
        administered = self._cedar_string_set(context.get("administeredGroups"))
        target = self._cedar_string(context.get("targetGroup"))
        if action_id == "manageUserGroup":
            return "IMPLICIT_DENY"
        if action_id == "manageGroupMembership":
            if target is not None and target in administered:
                return "ALLOW"
            return "IMPLICIT_DENY"
        if action_id == "readUserGroup":
            if resource_type == "UserGroupCollection":
                return "ALLOW" if administered else "IMPLICIT_DENY"
            if (
                resource_type == "UserGroup"
                and target is not None
                and target in administered
            ):
                return "ALLOW"
            return "IMPLICIT_DENY"
        if action_id == "searchDirectoryUsers":
            if resource_type == "UserDirectory" and administered:
                return "ALLOW"
            return "IMPLICIT_DENY"
        if action_id == "readUserGroupAuthority":
            if resource_type == "UserGroupAuthority":
                return "ALLOW"
            return "IMPLICIT_DENY"
        return "IMPLICIT_DENY"


# ---------------------------------------------------------------------------
# Self-tests for the policy fake below (task 2.3). They run explicitly:
# ``uv run --directory services/identity-access pytest tests/identity_access_principals.py -q``.
# ---------------------------------------------------------------------------


def _vp_request(
    *,
    principal: dict[str, object],
    action: str,
    resource: dict[str, object],
    context: dict[str, object],
    roles: tuple[str, ...] = (),
) -> dict[str, object]:
    entities = None
    if principal.get("entityType") == "User":
        entities = [
            {
                "identifier": principal,
                "attributes": {
                    "roles": {"set": [{"string": role} for role in roles]},
                    "sub": {"string": principal.get("entityId", "")},
                },
            }
        ]
    return {
        "policy_store_id": "store-test",
        "principal": principal,
        "action": {"actionType": "GalaxyIdentity::Action", "actionId": action},
        "resource": resource,
        "context": context,
        "entities": entities,
    }


def _cedar_set(items: list[str]) -> dict[str, object]:
    return {"set": [{"string": item} for item in items]}


def test_group_policy_client_allows_admin_on_every_group_action() -> None:
    from identity_access_principals import GroupPolicyClient

    client = GroupPolicyClient()
    admin_request = _vp_request(
        principal={"entityType": "User", "entityId": "admin-sub"},
        action="manageUserGroup",
        resource={"entityType": "UserGroup", "entityId": "collection"},
        context={"assignedCustomers": _cedar_set([])},
        roles=("admin",),
    )
    result = client.is_authorized(**admin_request)
    assert result.decision == "ALLOW"


def test_group_policy_client_group_admin_context_administered_groups_and_target() -> (
    None
):
    from identity_access_principals import GroupPolicyClient

    client = GroupPolicyClient()
    group_admin = {"entityType": "User", "entityId": "group-admin-sub"}
    administered = _cedar_set(["g-1"])

    allowed = client.is_authorized(
        **_vp_request(
            principal=group_admin,
            action="manageGroupMembership",
            resource={"entityType": "UserGroupMember", "entityId": "collection"},
            context={
                "administeredGroups": administered,
                "targetGroup": {"string": "g-1"},
            },
        )
    )
    assert allowed.decision == "ALLOW"
    other_group = client.is_authorized(
        **_vp_request(
            principal=group_admin,
            action="manageGroupMembership",
            resource={"entityType": "UserGroupMember", "entityId": "collection"},
            context={
                "administeredGroups": administered,
                "targetGroup": {"string": "g-2"},
            },
        )
    )
    assert other_group.decision == "IMPLICIT_DENY"
    # No targetGroup key in the context denies a group admin.
    missing_target = client.is_authorized(
        **_vp_request(
            principal=group_admin,
            action="manageGroupMembership",
            resource={"entityType": "UserGroupMember", "entityId": "collection"},
            context={"administeredGroups": administered},
        )
    )
    assert missing_target.decision == "IMPLICIT_DENY"
    # The recorded call carries the group-authority context.
    assert client.calls[-1]["context"]["administeredGroups"] == administered


def test_group_policy_client_read_search_authority_and_manage_rules() -> None:
    from identity_access_principals import GroupPolicyClient

    client = GroupPolicyClient()
    group_admin = {"entityType": "User", "entityId": "group-admin-sub"}
    administered = _cedar_set(["g-1"])

    def decide(
        action: str,
        resource: dict[str, object],
        context: dict[str, object],
        *,
        principal: dict[str, object] = group_admin,
        roles: tuple[str, ...] = (),
    ) -> str:
        return client.is_authorized(
            **_vp_request(
                principal=principal,
                action=action,
                resource=resource,
                context=context,
                roles=roles,
            )
        ).decision

    collection = {"entityType": "UserGroupCollection", "entityId": "collection"}
    item = {"entityType": "UserGroup", "entityId": "g-1"}
    directory = {"entityType": "UserDirectory", "entityId": "collection"}
    authority = {"entityType": "UserGroupAuthority", "entityId": "authority"}

    assert (
        decide("readUserGroup", collection, {"administeredGroups": administered})
        == "ALLOW"
    )
    assert (
        decide("readUserGroup", collection, {"administeredGroups": _cedar_set([])})
        == "IMPLICIT_DENY"
    )
    assert (
        decide(
            "readUserGroup",
            item,
            {"administeredGroups": administered, "targetGroup": {"string": "g-1"}},
        )
        == "ALLOW"
    )
    assert (
        decide(
            "readUserGroup",
            item,
            {"administeredGroups": administered, "targetGroup": {"string": "g-2"}},
        )
        == "IMPLICIT_DENY"
    )
    assert (
        decide("searchDirectoryUsers", directory, {"administeredGroups": administered})
        == "ALLOW"
    )
    assert (
        decide(
            "searchDirectoryUsers", directory, {"administeredGroups": _cedar_set([])}
        )
        == "IMPLICIT_DENY"
    )
    # The authority probe permits any authenticated User (booleans only).
    assert decide("readUserGroupAuthority", authority, {}) == "ALLOW"
    # manageUserGroup has no explicit permit: a group admin is denied.
    assert (
        decide(
            "manageUserGroup",
            {"entityType": "UserGroup", "entityId": "collection"},
            {"administeredGroups": administered},
        )
        == "IMPLICIT_DENY"
    )
    # A Client principal holds no permit for any new action.
    client_principal = {"entityType": "Client", "entityId": "client-m2m"}
    assert (
        decide(
            "readUserGroupAuthority",
            authority,
            {"administeredGroups": administered},
            principal=client_principal,
        )
        == "IMPLICIT_DENY"
    )


def test_group_policy_client_can_script_deny_and_outage() -> None:
    from galaxy_common.policy import IsAuthorizedResult
    from identity_access_principals import GroupPolicyClient

    admin_request = _vp_request(
        principal={"entityType": "User", "entityId": "admin-sub"},
        action="manageUserGroup",
        resource={"entityType": "UserGroup", "entityId": "collection"},
        context={},
        roles=("admin",),
    )

    denied = GroupPolicyClient(decision="EXPLICIT_DENY")
    assert denied.is_authorized(**admin_request) == IsAuthorizedResult(
        decision="EXPLICIT_DENY"
    )

    outage = GroupPolicyClient(outage=True)
    try:
        outage.is_authorized(**admin_request)
    except RuntimeError as exc:
        assert "unavailable" in str(exc).lower()
    else:
        raise AssertionError("outage client must raise")
    assert outage.calls

    raising = GroupPolicyClient(raises=TimeoutError("vp timeout"))
    try:
        raising.is_authorized(**admin_request)
    except TimeoutError:
        pass
    else:
        raise AssertionError("raises client must raise")
