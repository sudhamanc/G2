"""Test configuration for the project-management suite.

Sets the environment the handlers read at import (``GALAXY_AUTH_*``) and the
TM-05 testing-import marker, and provides the fakes every handler test needs:
a verified-caller injector (the JWT wiring itself is proven in py-common), a
fake policy client evaluating the project-management Cedar policy set (the
delivered permits plus the assign-projects-through-user-groups ``GroupQueue``/
``GroupTarget``/``AssignmentTarget`` permits and the opt-in group context
keys), the in-memory DSQL (``fakedb.FakeDSQL``) seeded with the PM→customer
assignment, the ``FakeDirectory`` directory stub, a fake hub publisher, a fake
product-order client, a fake party-account resolution client, a fake
event-dedupe table and the moto-backed idempotency table. No AWS anywhere.
The task 1.5 fake self-checks run once per session on detached connections.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Sequence
from typing import Any

import pytest

os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-test"
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web")
os.environ.setdefault("GALAXY_VP_POLICY_STORE_ID", "store-test")
# The consumer's dedupe table (consumer.py fails fast at import when it is
# missing — S-3); the fake table in the tests is keyed by this name.
os.environ.setdefault("EVENT_DEDUPE_TABLE_NAME", "galaxy-event-dedupe")
# Powertools needs a metrics namespace before the first add_metric
# serializes (the stack sets it in production).
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-test")

from fakedb import FakeDSQL, FakeDSQLProvider
from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult

from project_management import deps, m2m, upload_policy

#: The standard principals the handler tests inject.
ADMIN = Caller(kind="user", subject="user-admin", roles=("admin",))
PM = Caller(kind="user", subject="user-pm", roles=("customerProjectManager",))
ORDER_OPERATIONS = Caller(kind="user", subject="user-ops", roles=("orderOperations",))
M2M = Caller(kind="client", subject="client-project-management-m2m", roles=())

#: The customer the PM fixture is assigned to (the delivered assignment).
ASSIGNED_CUSTOMER = "c-1"
#: The customer the PM is NOT assigned to.
UNASSIGNED_CUSTOMER = "c-2"


class FakePolicyClient:
    """Records decisions; returns a scripted decision or raises.

    With the default ``decision="ALLOW"`` the fake evaluates the **policy
    semantics** of the Cedar policy set at unit level — the delivered permits
    plus (assign-projects-through-user-groups task 1.5) the ``GroupQueue``
    claim/assignment and read permits (the claim permit guarded by
    ``!(context has targetUserGroups)``, m-5834), ``GroupTarget`` (admin
    blanket only),
    ``readAssignmentTarget`` on ``AssignmentTarget`` and the ``has``-guards on
    omitted ``targetOwner``/``targetUserId`` context. The recorded ``calls``
    carry the full Cedar context (including the opt-in ``memberGroups``,
    ``targetUserGroups``, ``targetGroup`` and ``administeredGroups`` keys);
    :meth:`context_keys` returns the sorted key names of a call. A scripted
    ``decision`` (or ``raises``) overrides the evaluation (deny or fail on
    demand). The real-Cedar verification is the test stage (the m-0015
    lesson).
    """

    def __init__(
        self, decision: str = "ALLOW", raises: Exception | None = None
    ) -> None:
        self.decision = decision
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
        if self.decision != "ALLOW":
            return IsAuthorizedResult(decision=self.decision)
        return IsAuthorizedResult(
            decision=self._evaluate(principal, action, resource, context, entities)
        )

    def context_keys(self, index: int = -1) -> list[str]:
        """The sorted Cedar context keys recorded for a call (default: the last
        call) — the assertion hook for the opt-in group-context keys and the
        omitted ``targetOwner``/``targetUserId`` keys."""
        return sorted(self.calls[index]["context"].keys())

    @staticmethod
    def _context_has(context: dict[str, Any], key: str) -> bool:
        """Cedar ``context has <key>``: the key is present (an empty set is
        still present)."""
        return key in context

    @staticmethod
    def _context_string(context: dict[str, Any], key: str) -> str | None:
        """One Cedar string context value (``None`` when absent or not a
        string)."""
        value = context.get(key)
        if isinstance(value, dict):
            raw = value.get("string")
            return str(raw) if raw is not None else None
        return None

    def _evaluate_group_queue_assignment(self, context: dict[str, Any]) -> str:
        """The two ``GroupQueue`` assignment permits (design › D4,
        ``ProjectManagementGroupQueueClaim`` and
        ``ProjectManagementGroupQueueAssign``): the claim permit
        (``memberGroups.contains(targetGroup)`` AND
        ``!(context has targetUserGroups)`` — m-5834: a group-owned
        assign/transfer always passes ``targetUserGroups`` present-even-empty,
        so the guard keeps a plain member's assign/transfer off the claim
        permit) and the group-admin assignment permit
        (``administeredGroups.contains(targetGroup)`` and
        ``targetUserGroups.contains(targetGroup)``)."""
        if not self._context_has(context, "targetGroup"):
            return "IMPLICIT_DENY"
        target_group = self._context_string(context, "targetGroup")
        if target_group is None:
            return "IMPLICIT_DENY"
        if (
            self._context_has(context, "memberGroups")
            and not self._context_has(context, "targetUserGroups")
            and target_group in self._context_set(context, "memberGroups")
        ):
            return "ALLOW"
        if (
            self._context_has(context, "administeredGroups")
            and self._context_has(context, "targetUserGroups")
            and target_group in self._context_set(context, "administeredGroups")
            and target_group in self._context_set(context, "targetUserGroups")
        ):
            return "ALLOW"
        return "IMPLICIT_DENY"

    def _evaluate_group_queue_read(self, context: dict[str, Any]) -> str:
        """The two ``GroupQueue`` read permits (``ProjectManagementGroupQueueReadGroup``
        and ``ProjectManagementGroupQueueReadCollection``): the named-group form
        (member or admin of the named group) and the collection form (no
        ``targetGroup`` key and a non-empty ``administeredGroups`` or
        ``memberGroups`` set; an empty set is present but matches neither)."""
        if self._context_has(context, "targetGroup"):
            target_group = self._context_string(context, "targetGroup")
            if target_group is None:
                return "IMPLICIT_DENY"
            if self._context_has(
                context, "administeredGroups"
            ) and target_group in self._context_set(context, "administeredGroups"):
                return "ALLOW"
            if self._context_has(
                context, "memberGroups"
            ) and target_group in self._context_set(context, "memberGroups"):
                return "ALLOW"
            return "IMPLICIT_DENY"
        if self._context_has(context, "administeredGroups") and self._context_set(
            context, "administeredGroups"
        ):
            return "ALLOW"
        if self._context_has(context, "memberGroups") and self._context_set(
            context, "memberGroups"
        ):
            return "ALLOW"
        return "IMPLICIT_DENY"

    @staticmethod
    def _roles(entities: list[dict[str, Any]] | None) -> set[str]:
        if not entities:
            return set()
        attributes = entities[0].get("attributes") or {}
        roles = attributes.get("roles") or {}
        return {
            str(entry.get("string"))
            for entry in roles.get("set", [])
            if isinstance(entry, dict)
        }

    def _evaluate(
        self,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> str:
        """The unit-level stand-in for the Cedar policy set (design §5)."""
        kind = principal.get("entityType")
        roles = self._roles(entities)
        action_id = action.get("actionId")
        resource_type = resource.get("entityType")

        if action_id == "readProjectData":
            # assign-projects-through-user-groups: the group queue read is
            # user-only (a Client gets no group context and is denied); it is
            # permitted on ``GroupQueue`` by a member of the named group, an
            # administrator of it, or any caller with a membership/administration
            # for the collection form (never by the role alone).
            if resource_type == "GroupQueue":
                if kind == "Client":
                    return "IMPLICIT_DENY"
                if "admin" in roles:
                    return "ALLOW"
                return self._evaluate_group_queue_read(context)
            # The named-Client permit: Client principals pass — the exact
            # client-id pin is verified with real Cedar in the test stage.
            if kind == "Client":
                return "ALLOW"
            if "admin" in roles:
                return "ALLOW"
            if resource_type == "AssignmentTarget":
                # readAssignmentTarget is the action for this resource.
                return "IMPLICIT_DENY"
            # add-pm-assignment-and-checklists: the unassigned queue is the
            # shared claim pool — PM / PGM / admin may read it (the
            # ``UnassignedQueue`` resource type, ADR-0024 decision 5).
            if resource_type == "UnassignedQueue":
                if roles & {"customerProjectManager", "programManager"}:
                    return "ALLOW"
                return "IMPLICIT_DENY"
            if "customerProjectManager" not in roles:
                return "IMPLICIT_DENY"
            if resource_type == "ProjectCollection":
                # PM may read the collections — the handler row-filters.
                return "ALLOW"
            if resource_type == "ProjectRecord":
                assigned = self._context_set(context, "assignedCustomers")
                target = (context.get("targetCustomer") or {}).get("string")
                return "ALLOW" if target in assigned else "IMPLICIT_DENY"
            return "IMPLICIT_DENY"

        if action_id == "manageProjectData":
            if kind == "Client":
                return "ALLOW"
            if "admin" in roles:
                # The delivered adminFullAccess blanket permit (principal is
                # User — it never covers M2M).
                return "ALLOW"
            if not (roles & {"customerProjectManager", "orderOperations"}):
                return "IMPLICIT_DENY"
            if resource_type != "ProjectRecord":
                return "IMPLICIT_DENY"
            assigned = self._context_set(context, "assignedCustomers")
            target = (context.get("targetCustomer") or {}).get("string")
            return "ALLOW" if target in assigned else "IMPLICIT_DENY"

        if action_id == "manageProjectAssignment":
            # add-pm-assignment-and-checklists (ADR-0024): the assignment
            # action. A **unit-level stand-in** — the real Cedar permits
            # (owning-PM / supervising-PGM / admin on ProjectRecord, the
            # UnassignedQueue claim pool, the TM-3 ProjectAssignmentRule
            # scoping) are verified against real Cedar in the test stage
            # (task 12.4). M2M clients never assign.
            if kind == "Client":
                return "IMPLICIT_DENY"
            if "admin" in roles:
                return "ALLOW"
            # assign-projects-through-user-groups: ``GroupQueue`` carries the
            # group-admin assignment permit and the claim permit; ``GroupTarget``
            # has no permit beyond the admin blanket (denied by absence).
            if resource_type == "GroupQueue":
                return self._evaluate_group_queue_assignment(context)
            if resource_type == "GroupTarget":
                return "IMPLICIT_DENY"
            assigned = self._context_set(context, "assignedCustomers")
            supervised = self._context_set(context, "supervisedPMs")
            target_customer = (context.get("targetCustomer") or {}).get("string")
            target_owner = (context.get("targetOwner") or {}).get("string")
            target_user = (context.get("targetUserId") or {}).get("string")
            if resource_type == "UnassignedQueue":
                # The shared claim pool: PM / PGM / admin.
                return (
                    "ALLOW"
                    if roles & {"customerProjectManager", "programManager"}
                    else "IMPLICIT_DENY"
                )
            if resource_type == "ProjectAssignmentRule":
                # TM-3: a PGM only for supervised-coverage customers toward
                # supervised-PM targets; PMs do not maintain rules. The
                # delivered permit gains ``context has targetUserId`` so a group
                # target (no targetUserId) is an implicit deny, not an error.
                if (
                    self._context_has(context, "targetUserId")
                    and "programManager" in roles
                    and target_customer in assigned
                    and target_user in supervised
                ):
                    return "ALLOW"
                return "IMPLICIT_DENY"
            if resource_type == "ProjectChecklistTemplate":
                # Template CRUD: admin + program manager.
                return "ALLOW" if "programManager" in roles else "IMPLICIT_DENY"
            if resource_type == "ProjectRecord":
                # The owning PM (targetOwner == self, customer covered) or the
                # supervising PGM (targetOwner among its supervised PMs). The
                # delivered permit gains ``context has targetOwner`` so an
                # omitted owner (a group-owned row) is a deny by absence.
                if not self._context_has(context, "targetOwner"):
                    return "IMPLICIT_DENY"
                if (
                    "customerProjectManager" in roles
                    and target_owner == principal.get("entityId")
                    and target_customer in assigned
                ):
                    return "ALLOW"
                if "programManager" in roles and target_owner in supervised:
                    return "ALLOW"
                return "IMPLICIT_DENY"
            return "IMPLICIT_DENY"

        if action_id == "readAssignmentTarget":
            # The group admin of the owning group may list the eligible members
            # of that group (ProjectManagementReadAssignmentTarget); the admin
            # blanket covers it; a plain member is denied by absence.
            if kind == "Client":
                return "IMPLICIT_DENY"
            if "admin" in roles:
                return "ALLOW"
            if resource_type != "AssignmentTarget":
                return "IMPLICIT_DENY"
            if not self._context_has(context, "targetGroup"):
                return "IMPLICIT_DENY"
            if not self._context_has(context, "administeredGroups"):
                return "IMPLICIT_DENY"
            target_group = self._context_string(context, "targetGroup")
            if target_group is not None and target_group in self._context_set(
                context, "administeredGroups"
            ):
                return "ALLOW"
            return "IMPLICIT_DENY"

        return "IMPLICIT_DENY"

    @staticmethod
    def _context_set(context: dict[str, Any], key: str) -> set[str]:
        """A Cedar ``set`` context value as a Python set of strings."""
        return {
            str(entry.get("string"))
            for entry in (context.get(key) or {}).get("set", [])
            if isinstance(entry, dict)
        }


class FakeDirectory:
    """The identity-directory stub (task 1.5; design › Test design hooks ›
    Directory/policy fakes).

    Stands in for the additive ``galaxy_common.directory`` helpers the new
    call sites use: scripted results (``memberships``, ``administered_groups``,
    ``target_user_groups``, ``groups``, ``display_labels``,
    ``user_group_names``, ``covers``, ``active_users``,
    ``active_project_managers``, ``scopes``), a record of every call, the
    :attr:`group_queries` list (name of every group-scope helper invoked — the
    zero-extra-query assertion for a caller that does not opt in) and
    :attr:`fail_with`, raised by any helper (the fail-closed 503 cases). Wire
    it into the module under test with
    ``directory.patch(monkeypatch, "project_management.domain.assignment")``.
    """

    #: The methods :meth:`patch` installs when the target module imports the
    #: name (the shared directory helper surface).
    _PATCHABLE = (
        "administered_group_ids",
        "covers_customer",
        "customer_scope",
        "display_names",
        "group_authority_scope",
        "group_exists",
        "group_exists_in",
        "group_names",
        "group_names_for_users",
        "is_active_project_manager",
        "is_active_user",
        "member_group_ids",
        "resolve_scope",
        "target_user_group_ids",
    )
    #: The helpers counted as group-scope queries.
    _GROUP_HELPERS = frozenset(
        {
            "administered_group_ids",
            "group_authority_scope",
            "group_exists",
            "group_exists_in",
            "group_names",
            "group_names_for_users",
            "member_group_ids",
            "target_user_group_ids",
        }
    )

    def __init__(self) -> None:
        self.fail_with: Exception | None = None
        # Scripted results.
        self.covers: set[tuple[str, str]] = set()
        self.active_users: set[str] = set()
        self.active_project_managers: set[str] = set()
        self.memberships: dict[str, list[str]] = {}
        self.administered_groups: dict[str, list[str]] = {}
        self.target_user_groups: dict[str, list[str]] = {}
        self.groups: dict[str, str] = {}
        self.display_labels: dict[str, str] = {}
        self.user_group_names: dict[str, list[tuple[str, str]]] = {}
        self.scopes: dict[str, tuple[list[str], list[str]]] = {}
        # Recorded calls (helper name, positional args) and the group-scope
        # subset.
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.group_queries: list[str] = []

    def _record(self, name: str, *args: Any, group_scope: bool | None = None) -> None:
        self.calls.append((name, args))
        is_group_scope = (
            name in self._GROUP_HELPERS if group_scope is None else group_scope
        )
        if is_group_scope:
            self.group_queries.append(name)

    def _maybe_fail(self) -> None:
        if self.fail_with is not None:
            raise self.fail_with

    @property
    def any_group_query_ran(self) -> bool:
        """True when any group-scope helper has been called since the last
        :meth:`reset_calls`."""
        return bool(self.group_queries)

    def reset_calls(self) -> None:
        """Clear the recorded calls and the group-scope record."""
        self.calls.clear()
        self.group_queries.clear()

    def patch(self, monkeypatch: pytest.MonkeyPatch, *modules: Any) -> None:
        """Replace the directory helpers on each module (a module object or its
        dotted path) with this stub's methods; only names the module already
        imports are replaced."""
        from importlib import import_module

        for module in modules:
            resolved = import_module(module) if isinstance(module, str) else module
            for name in self._PATCHABLE:
                if hasattr(resolved, name):
                    monkeypatch.setattr(resolved, name, getattr(self, name))

    # -- group membership and authority ------------------------------------
    def member_group_ids(self, user_id: str, provider: Any = None) -> list[str]:
        self._record("member_group_ids", user_id)
        self._maybe_fail()
        return list(self.memberships.get(user_id, []))

    def target_user_group_ids(self, user_id: str, provider: Any = None) -> list[str]:
        self._record("target_user_group_ids", user_id)
        self._maybe_fail()
        if user_id in self.target_user_groups:
            return list(self.target_user_groups[user_id])
        return list(self.memberships.get(user_id, []))

    def group_authority_scope(
        self, user_id: str, provider: Any = None
    ) -> tuple[list[str], list[str]]:
        self._record("group_authority_scope", user_id)
        self._maybe_fail()
        return (
            list(self.memberships.get(user_id, [])),
            list(self.administered_groups.get(user_id, [])),
        )

    def administered_group_ids(self, user_id: str, provider: Any = None) -> list[str]:
        self._record("administered_group_ids", user_id)
        self._maybe_fail()
        return list(self.administered_groups.get(user_id, []))

    def group_exists(self, group_id: str, provider: Any = None) -> bool:
        self._record("group_exists", group_id)
        self._maybe_fail()
        return group_id in self.groups

    def group_exists_in(self, conn: Any, group_id: str) -> bool:
        self._record("group_exists_in", group_id)
        self._maybe_fail()
        return group_id in self.groups

    def group_names(
        self, group_ids: Sequence[str], provider: Any = None
    ) -> dict[str, str]:
        self._record("group_names", tuple(group_ids))
        self._maybe_fail()
        return {gid: self.groups[gid] for gid in group_ids if gid in self.groups}

    def display_names(
        self, user_ids: Sequence[str], provider: Any = None
    ) -> dict[str, str]:
        self._record("display_names", tuple(user_ids), group_scope=False)
        self._maybe_fail()
        return {
            uid: self.display_labels[uid]
            for uid in user_ids
            if uid in self.display_labels
        }

    def group_names_for_users(
        self, user_ids: Sequence[str], provider: Any = None
    ) -> dict[str, list[tuple[str, str]]]:
        self._record("group_names_for_users", tuple(user_ids))
        self._maybe_fail()
        return {
            uid: list(self.user_group_names[uid])
            for uid in user_ids
            if uid in self.user_group_names
        }

    # -- delivered directory helpers the handlers also call ----------------
    def covers_customer(
        self, user_id: str, customer_external_id: str, provider: Any = None
    ) -> bool:
        self._record("covers_customer", user_id, customer_external_id)
        self._maybe_fail()
        return (user_id, customer_external_id) in self.covers

    def is_active_user(self, user_id: str, provider: Any = None) -> bool:
        self._record("is_active_user", user_id)
        self._maybe_fail()
        return user_id in self.active_users

    def is_active_project_manager(self, user_id: str, provider: Any = None) -> bool:
        self._record("is_active_project_manager", user_id)
        self._maybe_fail()
        return user_id in self.active_project_managers

    def customer_scope(
        self, user_id: str, roles: Sequence[str], provider: Any = None
    ) -> tuple[list[str], list[str]]:
        self._record("customer_scope", user_id)
        self._maybe_fail()
        assigned, supervised = self.scopes.get(user_id, ([], []))
        return list(assigned), list(supervised)

    def resolve_scope(
        self,
        user_id: str,
        roles: Sequence[str],
        *,
        include_administered_groups: bool = False,
        provider: Any = None,
    ) -> Any:
        from galaxy_common.directory import DirectoryScope

        self._record(
            "resolve_scope",
            user_id,
            group_scope=include_administered_groups,
        )
        self._maybe_fail()
        assigned, supervised = self.scopes.get(user_id, ([], []))
        administered = (
            list(self.administered_groups.get(user_id, []))
            if include_administered_groups
            else []
        )
        return DirectoryScope(
            assigned_customers=list(assigned),
            supervised_pm_ids=list(supervised),
            administered_groups=administered,
        )


class FakePublisher:
    """Collects published envelopes; satisfies the ``Publisher`` protocol."""

    def __init__(self, raises: Exception | None = None) -> None:
        self.published: list[dict[str, Any]] = []
        self.raises = raises

    def publish(self, envelope: dict[str, Any]) -> None:
        if self.raises is not None:
            raise self.raises
        self.published.append(envelope)


class FakeOrderClient:
    """The product-order read fake (design §3): scriptable order resources
    and failures."""

    def __init__(self) -> None:
        self.orders: dict[str, dict[str, Any]] = {}
        self.fail_with: Exception | None = None
        self.requested: list[str] = []

    def get_order(self, order_id: str) -> dict[str, Any]:
        self.requested.append(order_id)
        if self.fail_with is not None:
            raise self.fail_with
        if order_id not in self.orders:
            from galaxy_common.tmf import TmfApiError, TmfErrorKind

            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=f"product order '{order_id}' does not exist",
            )
        return self.orders[order_id]


class FakePartyClient:
    """The party-account customer-reference resolution fake (design §3 step
    2 / D12): scriptable canonical resolutions and failures. By default a
    reference resolves to itself with no name (the registry stand-in)."""

    def __init__(self) -> None:
        #: external id -> (canonical external id, name)
        self.resolved: dict[str, tuple[str, str | None]] = {}
        self.fail_with: Exception | None = None
        self.requested: list[str] = []

    def resolve_customer(self, external_id: str) -> tuple[str, str | None]:
        self.requested.append(external_id)
        if self.fail_with is not None:
            raise self.fail_with
        return self.resolved.get(external_id, (external_id, None))


class FakeDedupeTable:
    """The event-dedupe table fake (the service-ordering claim pattern)."""

    def __init__(self) -> None:
        self.claims: set[str] = set()

    def put_item(self, *, Item: dict[str, Any], ConditionExpression: str) -> None:
        from botocore.exceptions import ClientError

        key = str(Item["consumer_event_id"])
        if key in self.claims:
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem"
            )
        self.claims.add(key)

    def delete_item(self, *, Key: dict[str, Any]) -> None:
        self.claims.discard(str(Key["consumer_event_id"]))


class FakeDynamoResource:
    """The boto3 DynamoDB **resource** fake (``Table(name)`` surface)."""

    def __init__(self) -> None:
        self.tables: dict[str, FakeDedupeTable] = {}

    def Table(self, name: str) -> FakeDedupeTable:
        return self.tables.setdefault(name, FakeDedupeTable())


class FakeS3:
    """The S3 seam fake (add-project-documents-and-notes): records presigns /
    HEADs / copies / deletes and stores objects in a dict (no AWS). The
    handler tests assert the call log (e.g. **no presign** when Cedar denies)."""

    def __init__(self) -> None:
        #: key -> (body bytes, content type)
        self.objects: dict[str, tuple[bytes, str]] = {}
        #: (method, key, params, expires) per presign call
        self.presigns: list[tuple[str, str | None, dict[str, Any], int | None]] = []
        self.head_calls: list[str] = []
        self.copies: list[tuple[str, str]] = []
        self.deletes: list[str] = []

    def generate_presigned_url(
        self,
        method: str,
        Params: dict[str, Any] | None = None,
        ExpiresIn: int | None = None,
    ) -> str:
        params = Params or {}
        key = params.get("Key")
        self.presigns.append((method, key, params, ExpiresIn))
        return (
            f"https://s3.us-east-2.amazonaws.com/{key}?X-Amz-Expires={ExpiresIn}&sig=x"
        )

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self.head_calls.append(Key)
        if Key not in self.objects:
            from botocore.exceptions import ClientError

            raise ClientError(
                {"Error": {"Code": "404", "Message": "not found"}}, "HeadObject"
            )
        body, content_type = self.objects[Key]
        return {"ContentLength": len(body), "ContentType": content_type}

    def copy_object(self, *, Bucket: str, Key: str, CopySource: dict[str, str]) -> None:
        src = CopySource["Key"]
        self.copies.append((src, Key))
        if src in self.objects:
            self.objects[Key] = self.objects[src]

    def delete_object(self, *, Bucket: str, Key: str) -> None:
        self.deletes.append(Key)
        self.objects.pop(Key, None)

    def put_object(
        self, *, Bucket: str, Key: str, Body: bytes, ContentType: str
    ) -> None:
        self.objects[Key] = (Body, ContentType)

    def presign_keys(self, method: str) -> list[str | None]:
        return [key for (m, key, _params, _exp) in self.presigns if m == method]


class FakeSSM:
    """The SSM Parameter Store fake (add-project-documents-and-notes): a
    scriptable ``document-policy`` parameter value and failure."""

    def __init__(self, policy: dict[str, Any] | None = None) -> None:
        self.policy = policy or {
            "maxFileSizeBytes": 26214400,
            "allowedMimeTypes": [
                "application/pdf",
                "image/png",
                "image/jpeg",
                "text/plain",
            ],
            "customDocumentTypes": [],
        }
        self.fail_with: Exception | None = None
        self.calls: list[str] = []

    def get_parameter(self, *, Name: str) -> dict[str, Any]:
        import json

        self.calls.append(Name)
        if self.fail_with is not None:
            raise self.fail_with
        return {"Parameter": {"Value": json.dumps(self.policy)}}


def make_order(
    order_id: str,
    *,
    customer: str = ASSIGNED_CUSTOMER,
    customer_name: str = "Acme Corp",
    state: str = "acknowledged",
    places: list[dict[str, Any]] | None = None,
    items: list[dict[str, Any]] | None = None,
    requested_completion_date: str | None = "2027-03-31T00:00:00+00:00",
) -> dict[str, Any]:
    """A product-order resource in the product-ordering contract shape."""
    order: dict[str, Any] = {
        "id": order_id,
        "@type": "ProductOrder",
        "state": state,
        "relatedParty": [
            {
                "role": "customer",
                "partyOrPartyRole": {
                    "@type": "PartyRef",
                    "id": customer,
                    "name": customer_name,
                },
            }
        ],
    }
    if places is not None:
        order["place"] = places
    if items is not None:
        order["productOrderItem"] = items
    if requested_completion_date is not None:
        order["requestedCompletionDate"] = requested_completion_date
    return order


@pytest.fixture(autouse=True)
def _reset_deps() -> Any:
    deps.reset()
    m2m.reset_token_cache()
    # add-project-documents-and-notes: the upload-policy reader caches per
    # execution environment — drop it so a test's fake SSM never leaks into the
    # next test (the design's cache-bypass hook for tests).
    upload_policy.reset_policy_reader()
    yield
    deps.reset()
    m2m.reset_token_cache()
    upload_policy.reset_policy_reader()


@pytest.fixture
def as_caller(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Inject a verified caller, bypassing JWT (the auth wiring is proven in
    py-common's test_auth/test_handler; here we test handler logic)."""

    def _set(caller: Caller | None) -> None:
        def fake_authenticate(event: Any, config: Any) -> Caller | None:
            if caller is not None:
                auth_module._current_caller.set(caller)
            return caller

        monkeypatch.setattr("galaxy_common.handler.authenticate", fake_authenticate)

    return _set


@pytest.fixture
def vp() -> FakePolicyClient:
    client = FakePolicyClient()
    deps.set_vp_client(client)
    return client


@pytest.fixture
def directory() -> FakeDirectory:
    """The identity-directory stub (assign-projects-through-user-groups task
    1.5): scripted results, ``fail_with`` for the fail-closed 503 cases and
    ``group_queries`` to assert no group-scope query ran for a caller that does
    not opt in. Wire it with
    ``directory.patch(monkeypatch, "project_management.domain.assignment")``."""
    return FakeDirectory()


def _assert_fake_resolves_group_coverage() -> None:
    """Fixture-driven self-check of the fake's effective-coverage resolution
    (add-user-groups task 2.4): a group member resolves the group's covered
    customers (direct assignments ∪ group-covered customers) through the
    fake, and removing the membership revokes coverage on the next resolution
    (design › Shared resolution and policy helper; ADR-0051). Runs on a
    detached connection so the fixture connection's tables and executed log
    stay clean for the test."""
    from galaxy_common.directory import (
        administered_group_ids,
        covers_customer,
        customer_scope,
    )

    check = FakeDSQL()
    check.seed(
        "identity_customer_assignment",
        [{"user_id": "self-check-pm", "customer_key": "self-check-direct"}],
    )
    check.seed_user_group("g-self-check", "Self check group")
    check.seed_user_group_member("g-self-check", "self-check-pm")
    check.seed_user_group_customer("g-self-check", "self-check-group")
    check.seed_user_group_admin("g-self-check", "self-check-admin")
    provider: Any = FakeDSQLProvider(check)
    roles = ("customerProjectManager",)

    scope, supervised = customer_scope("self-check-pm", roles, provider=provider)
    assert scope == ["self-check-direct", "self-check-group"], (
        f"effective coverage missing the group-covered customer: {scope!r}"
    )
    assert supervised == []
    assert covers_customer("self-check-pm", "self-check-group", provider=provider)
    assert not covers_customer("self-check-pm", "self-check-other", provider=provider)

    # Group administration alone grants no coverage (ADR-0051).
    assert administered_group_ids("self-check-admin", provider=provider) == [
        "g-self-check"
    ]
    admin_scope, _ = customer_scope("self-check-admin", roles, provider=provider)
    assert admin_scope == []

    # Removal revokes coverage on the very next resolution (no cache).
    check.remove_user_group_member("g-self-check", "self-check-pm")
    scope_after, _ = customer_scope("self-check-pm", roles, provider=provider)
    assert scope_after == ["self-check-direct"], (
        f"group membership removal did not revoke coverage: {scope_after!r}"
    )
    assert not covers_customer("self-check-pm", "self-check-group", provider=provider)


def _assert_fake_answers_new_assignment_sql() -> None:
    """Self-check of ``FakeDSQL``'s new SQL vocabulary (task 1.5; design ›
    Data model › Repository and domain SQL): the ``_DISPLAY_NAME_SQL``
    projection (``btrim``/``NULLIF``/``COALESCE``), ``= ANY(%s)`` list binds
    including an empty list, the ``owner_group_id`` columns, the batched
    directory reads, the eligible-target count/page queries with ``EXISTS``
    subqueries and ``ILIKE %s ESCAPE '\\'``, the group-name and group-exists
    reads and the conditional ownership updates. Runs on a detached connection
    so the fixture connection's tables and executed log stay clean."""
    from datetime import UTC, datetime

    from galaxy_common.db import transaction
    from galaxy_common.directory import (
        display_names,
        escape_like,
        group_authority_scope,
        group_exists,
        group_exists_in,
        group_names,
        group_names_for_users,
        member_group_ids,
        target_user_group_ids,
    )

    check = FakeDSQL()
    provider: Any = FakeDSQLProvider(check)
    now = datetime(2026, 12, 14, 9, 0, 0, tzinfo=UTC)

    # -- directory seed rows (default rows: display_name/email absent = null) --
    check.seed(
        "identity_user",
        [
            {
                "user_id": "u-name",
                "display_name": " Ann ",
                "email": "ann@example.internal",
                "status": "active",
            },
            {
                "user_id": "u-mail",
                "display_name": "   ",
                "email": "bob@example.internal",
                "status": "active",
            },
            {
                "user_id": "u-id",
                "display_name": None,
                "email": None,
                "status": "active",
            },
            {"user_id": "u-default", "status": "active"},
        ],
    )
    check.seed_user_group("g-1", "Connectivity PMs")
    check.seed_user_group("g-2", "Field Services")
    check.seed_user_group_member("g-1", "u-name")
    check.seed_user_group_member("g-2", "u-name")
    check.seed_user_group_member("g-1", "u-mail")
    check.seed_user_group_admin("g-2", "u-admin")

    # -- display_names: the shared DISPLAY_NAME_SQL projection, precedence
    #    trimmed recorded name → email → identifier; missing row omitted; the
    #    default seed row (no display_name/email keys) reads as null columns --
    names = display_names(
        ["u-name", "u-mail", "u-id", "u-default", "u-missing"], provider=provider
    )
    assert names == {
        "u-name": "Ann",
        "u-mail": "bob@example.internal",
        "u-id": "u-id",
        "u-default": "u-default",
    }, f"display-name projection mismatch: {names!r}"

    # -- group names, group names for users, member/target groups, authority,
    #    group existence --
    assert group_names(["g-1", "g-missing"], provider=provider) == {
        "g-1": "Connectivity PMs"
    }
    assert group_names_for_users(["u-name", "u-missing"], provider=provider) == {
        "u-name": [("g-1", "Connectivity PMs"), ("g-2", "Field Services")]
    }
    assert member_group_ids("u-name", provider=provider) == ["g-1", "g-2"]
    assert target_user_group_ids("u-mail", provider=provider) == ["g-1"]
    members, admins = group_authority_scope("u-admin", provider=provider)
    assert members == [] and admins == ["g-2"]
    assert group_exists("g-1", provider=provider)
    assert not group_exists("g-missing", provider=provider)
    assert (
        transaction(lambda conn: group_exists_in(conn, "g-1"), provider=provider)
        is True
    )
    assert (
        transaction(lambda conn: group_exists_in(conn, "g-missing"), provider=provider)
        is False
    )

    # -- empty input: zero queries for the batched reads --
    before = len(check.executed)
    assert display_names([], provider=provider) == {}
    assert group_names([], provider=provider) == {}
    assert group_names_for_users([], provider=provider) == {}
    assert len(check.executed) == before, "empty-input directory reads must not query"

    # -- the empty ANY(%s) list: a generic read matches nothing, and the claim
    #    update with an empty membership list matches only the unassigned row --
    check.seed(
        "project_customer_project",
        [
            {
                "id": "proj-unassigned",
                "owner_user_id": None,
                "state": "active",
                "created_at": now,
            },
            {
                "id": "proj-group",
                "owner_user_id": None,
                "owner_group_id": "g-1",
                "state": "active",
                "created_at": now,
            },
            # Default seed row: no owner_group_id key → null column on read.
            {
                "id": "proj-default",
                "owner_user_id": "pm-1",
                "state": "active",
                "created_at": now,
            },
        ],
    )
    rows = check.execute(
        "SELECT id, owner_group_id FROM project_customer_project WHERE id = %s",
        ("proj-default",),
    ).fetchall()
    assert rows == [("proj-default", None)], f"null owner_group_id projection: {rows!r}"
    assert (
        check.execute(
            "SELECT id FROM project_customer_project WHERE id = ANY(%s)", ([],)
        ).fetchall()
        == []
    )
    assert (
        check.execute(
            "SELECT id FROM project_customer_project WHERE owner_group_id = ANY(%s)",
            ([],),
        ).fetchall()
        == []
    )

    claim_sql = (
        "UPDATE project_customer_project SET owner_user_id = %s, "
        "owner_group_id = NULL, updated_at = now() "
        "WHERE id = %s AND owner_user_id IS NULL "
        "AND (owner_group_id IS NULL OR owner_group_id = ANY(%s))"
    )
    result = check.execute(claim_sql, ("caller-1", "proj-group", []))
    assert result.rowcount == 0, "an empty member list must not claim a group-owned row"
    result = check.execute(claim_sql, ("caller-1", "proj-unassigned", []))
    assert result.rowcount == 1
    claimed = next(
        row
        for row in check.tables["project_customer_project"]
        if row["id"] == "proj-unassigned"
    )
    assert claimed["owner_user_id"] == "caller-1"
    assert claimed["owner_group_id"] is None
    result = check.execute(claim_sql, ("caller-2", "proj-group", ["g-1"]))
    assert result.rowcount == 1
    claimed_group = next(
        row
        for row in check.tables["project_customer_project"]
        if row["id"] == "proj-group"
    )
    assert claimed_group["owner_user_id"] == "caller-2"
    assert claimed_group["owner_group_id"] is None
    assert check.execute(claim_sql, ("caller-3", "proj-default", ["g-1"])).rowcount == 0

    # -- the conditional assign/transfer updates (nested OR/AND predicates) --
    check.seed(
        "project_customer_project",
        [
            {
                "id": "proj-g2",
                "owner_user_id": None,
                "owner_group_id": "g-1",
                "state": "active",
            },
            {
                "id": "proj-p2",
                "owner_user_id": "pm-1",
                "owner_group_id": None,
                "state": "active",
            },
        ],
    )
    assign_person_sql = (
        "UPDATE project_customer_project SET owner_user_id = %s, "
        "owner_group_id = NULL, updated_at = now() "
        "WHERE id = %s AND state = 'active' "
        "AND ((owner_user_id IS NULL AND owner_group_id IS NULL) "
        "OR owner_user_id = %s OR owner_group_id = %s)"
    )
    assign_group_sql = (
        "UPDATE project_customer_project SET owner_group_id = %s, "
        "owner_user_id = NULL, updated_at = now() "
        "WHERE id = %s AND state = 'active' "
        "AND ((owner_user_id IS NULL AND owner_group_id IS NULL) "
        "OR owner_user_id = %s OR owner_group_id = %s)"
    )
    assert (
        check.execute(assign_person_sql, ("pm-2", "proj-g2", None, "g-1")).rowcount == 1
    )
    assigned_person = next(
        row
        for row in check.tables["project_customer_project"]
        if row["id"] == "proj-g2"
    )
    assert assigned_person["owner_user_id"] == "pm-2"
    assert assigned_person["owner_group_id"] is None
    # A stale previous owner matches no row (SQL NULL = NULL is never true).
    assert (
        check.execute(assign_person_sql, ("pm-2", "proj-p2", "pm-stale", None)).rowcount
        == 0
    )
    assert (
        check.execute(assign_person_sql, ("pm-2", "proj-p2", "pm-1", None)).rowcount
        == 1
    )
    assert (
        check.execute(assign_group_sql, ("g-2", "proj-p2", "pm-2", None)).rowcount == 1
    )
    assigned_group = next(
        row
        for row in check.tables["project_customer_project"]
        if row["id"] == "proj-p2"
    )
    assert assigned_group["owner_group_id"] == "g-2"
    assert assigned_group["owner_user_id"] is None
    assert (
        check.execute(assign_group_sql, ("g-2", "proj-p2", "pm-stale", None)).rowcount
        == 0
    )

    # -- the group queue reads (count + page + empty ANY(%s) list) --
    check.seed(
        "project_customer_project",
        [
            {
                "id": "proj-q1",
                "owner_group_id": "g-1",
                "created_at": datetime(2026, 12, 1, tzinfo=UTC),
            },
            {
                "id": "proj-q2",
                "owner_group_id": "g-1",
                "created_at": datetime(2026, 12, 2, tzinfo=UTC),
            },
            {
                "id": "proj-q3",
                "owner_group_id": "g-2",
                "created_at": datetime(2026, 12, 3, tzinfo=UTC),
            },
        ],
    )
    count_rows = check.execute(
        "SELECT COUNT(*) FROM project_customer_project WHERE owner_group_id = ANY(%s)",
        (["g-1"],),
    ).fetchall()
    assert count_rows == [(2,)]
    page_rows = check.execute(
        "SELECT id, owner_group_id FROM project_customer_project "
        "WHERE owner_group_id = ANY(%s) ORDER BY created_at ASC, id ASC "
        "LIMIT %s OFFSET %s",
        (["g-1"], 10, 0),
    ).fetchall()
    assert [row[0] for row in page_rows] == ["proj-q1", "proj-q2"]
    assert check.execute(
        "SELECT COUNT(*) FROM project_customer_project WHERE owner_group_id = ANY(%s)",
        ([],),
    ).fetchall() == [(0,)]

    # -- history and rule inserts carry the new owner_group_id/target_group_id
    #    columns --
    check.execute(
        "INSERT INTO project_assignment_history "
        "(customer_project_id, previous_owner_user_id, previous_owner_group_id, "
        "owner_user_id, owner_group_id, mode, actor_user_id, acted_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        ("proj-g2", None, "g-1", "pm-2", None, "assign", "admin-1", now),
    )
    history = check.tables["project_assignment_history"][0]
    assert history["previous_owner_group_id"] == "g-1"
    assert history["previous_owner_user_id"] is None
    assert history["owner_group_id"] is None

    check.execute(
        "INSERT INTO project_assignment_rule "
        "(id, priority, customer_external_id, target_user_id, target_group_id, "
        "active) VALUES (%s, %s, %s, %s, %s, %s)",
        ("rule-1", 10, "c-1", None, "g-1", True),
    )
    rule_rows = check.execute(
        "SELECT id, priority, customer_external_id, target_user_id, "
        "target_group_id, active FROM project_assignment_rule "
        "WHERE active = %s ORDER BY priority ASC",
        (True,),
    ).fetchall()
    assert rule_rows[0][3] is None and rule_rows[0][4] == "g-1"
    check.execute(
        "UPDATE project_assignment_rule SET priority = %s, "
        "customer_external_id = %s, target_user_id = %s, target_group_id = %s, "
        "active = %s, updated_at = now() WHERE id = %s",
        (20, "c-2", None, "g-2", True, "rule-1"),
    )
    assert check.tables["project_assignment_rule"][0]["target_group_id"] == "g-2"

    # -- eligible-target SQL (person: project and task; group) with the
    #    EXISTS subqueries and the ILIKE %s ESCAPE '\' predicate --
    elig = FakeDSQL()
    elig_provider: Any = FakeDSQLProvider(elig)
    eligible_people = [
        ("pm-active", "Ann Cover", "ann@example.internal", "active", True),
        ("pm-percent", "100% Coverage", "p@example.internal", "active", True),
        ("pm-other", "100X Coverage", "x@example.internal", "active", True),
        ("pm-underscore", "a_b pm", "u@example.internal", "active", True),
        ("pm-other2", "aXb pm", "u2@example.internal", "active", True),
        ("pm-backslash", "Back\\Slash PM", "b@example.internal", "active", True),
        ("pm-inactive", "Idle PM", "i@example.internal", "disabled", True),
        ("user-no-role", "No Role", "n@example.internal", "active", False),
        ("pm-group-only", "Group Only", "go@example.internal", "active", True),
    ]
    elig.seed(
        "identity_user",
        [
            {
                "user_id": user_id,
                "display_name": label,
                "email": email,
                "status": status,
            }
            for (user_id, label, email, status, _is_pm) in eligible_people
        ],
    )
    elig.seed("identity_role", [{"id": "role-pm", "name": "customerProjectManager"}])
    elig.seed(
        "identity_user_role",
        [
            {"user_id": user_id, "role_id": "role-pm"}
            for (user_id, _label, _email, _status, is_pm) in eligible_people
            if is_pm
        ],
    )
    elig.seed(
        "identity_customer_assignment",
        [
            {"user_id": user_id, "customer_key": "c-1"}
            for (user_id, _label, _email, _status, _is_pm) in eligible_people
            if user_id != "pm-group-only"
        ],
    )
    elig.seed_user_group("g-elig", "Eligible Group")
    elig.seed_user_group_member("g-elig", "pm-group-only")
    elig.seed_user_group_customer("g-elig", "c-1")

    display_name_sql = (
        "COALESCE(NULLIF(btrim(u.display_name), ''), NULLIF(u.email, ''), u.user_id)"
    )
    eligible_where = (
        "u.status = 'active' "
        "AND EXISTS (SELECT 1 FROM identity_user_role ur "
        "JOIN identity_role r ON r.id = ur.role_id "
        "WHERE ur.user_id = u.user_id AND r.name = 'customerProjectManager') "
        "AND (EXISTS (SELECT 1 FROM identity_customer_assignment ca "
        "WHERE ca.user_id = u.user_id AND ca.customer_key = %s) "
        "OR EXISTS (SELECT 1 FROM identity_user_group_member m "
        "JOIN identity_user_group_customer c ON c.group_id = m.group_id "
        "WHERE m.user_id = u.user_id AND c.customer_key = %s))"
    )
    search_predicate = (
        " AND (" + display_name_sql + " ILIKE %s ESCAPE '\\' "
        "OR EXISTS (SELECT 1 FROM identity_user_group_member sm "
        "JOIN identity_user_group g ON g.id = sm.group_id "
        "WHERE sm.user_id = u.user_id AND g.name ILIKE %s ESCAPE '\\'))"
    )
    person_where_base = (
        "SELECT u.user_id, "
        + display_name_sql
        + " AS display_name FROM identity_user u WHERE "
        + eligible_where
    )
    page_tail = " ORDER BY display_name ASC, u.user_id ASC LIMIT %s OFFSET %s"
    person_count_sql = "SELECT count(*) FROM identity_user u WHERE " + eligible_where
    assert elig.execute(person_count_sql, ("c-1", "c-1")).fetchall() == [(7,)]
    all_page = elig.execute(
        person_where_base + page_tail, ("c-1", "c-1", 10, 0)
    ).fetchall()
    assert [row[0] for row in all_page] == [
        "pm-percent",
        "pm-other",
        "pm-active",
        "pm-backslash",
        "pm-group-only",
        "pm-other2",
        "pm-underscore",
    ], f"eligible person page order: {all_page!r}"

    def search_page(term: str) -> list[tuple[Any, ...]]:
        pattern = f"%{escape_like(term)}%"
        return elig.execute(
            person_where_base + search_predicate + page_tail,
            ("c-1", "c-1", pattern, pattern, 10, 0),
        ).fetchall()

    assert search_page("100%") == [("pm-percent", "100% Coverage")]
    assert search_page("a_b") == [("pm-underscore", "a_b pm")]
    assert search_page("Back\\Slash") == [("pm-backslash", "Back\\Slash PM")]
    assert search_page("ann cover") == [("pm-active", "Ann Cover")]
    assert search_page("eligible group") == [("pm-group-only", "Group Only")]
    assert search_page("no-match-term") == []
    assert elig.execute(
        person_count_sql + search_predicate,
        ("c-1", "c-1", f"%{escape_like('100%')}%", f"%{escape_like('100%')}%"),
    ).fetchall() == [(1,)]

    group_predicate = (
        " AND EXISTS (SELECT 1 FROM identity_user_group_member gm "
        "WHERE gm.user_id = u.user_id AND gm.group_id = %s)"
    )
    assert elig.execute(
        person_count_sql + group_predicate, ("c-1", "c-1", "g-elig")
    ).fetchall() == [(1,)]
    assert elig.execute(
        person_where_base + group_predicate + page_tail,
        ("c-1", "c-1", "g-elig", 10, 0),
    ).fetchall() == [("pm-group-only", "Group Only")]

    task_where = "u.status = 'active' AND u.user_id <> COALESCE(%s, '')"
    task_where_base = (
        "SELECT u.user_id, "
        + display_name_sql
        + " AS display_name FROM identity_user u WHERE "
        + task_where
    )
    task_count_sql = "SELECT count(*) FROM identity_user u WHERE " + task_where
    assert elig.execute(task_count_sql, ("pm-active",)).fetchall() == [(7,)]
    assert elig.execute(task_count_sql, (None,)).fetchall() == [(8,)]
    assert elig.execute(
        task_where_base + search_predicate + page_tail,
        ("pm-active", f"%{escape_like('pm')}%", f"%{escape_like('pm')}%", 10, 0),
    ).fetchall() == [
        ("pm-backslash", "Back\\Slash PM"),
        ("pm-other2", "aXb pm"),
        ("pm-underscore", "a_b pm"),
    ]

    group_count_sql = "SELECT count(*) FROM identity_user_group g"
    group_where_base = "SELECT g.id, g.name FROM identity_user_group g"
    group_tail = " ORDER BY g.name_normalized ASC, g.id ASC LIMIT %s OFFSET %s"
    assert elig.execute(group_count_sql).fetchall() == [(1,)]
    assert elig.execute(group_where_base + group_tail, (10, 0)).fetchall() == [
        ("g-elig", "Eligible Group")
    ]
    group_search = " WHERE g.name ILIKE %s ESCAPE '\\'"
    group_pattern = f"%{escape_like('Eligible')}%"
    assert elig.execute(
        group_count_sql + group_search, (group_pattern,)
    ).fetchall() == [(1,)]
    assert elig.execute(
        group_where_base + group_search + group_tail, (group_pattern, 10, 0)
    ).fetchall() == [("g-elig", "Eligible Group")]
    assert elig.execute(
        group_count_sql + group_search, (f"%{escape_like('Nope')}%",)
    ).fetchall() == [(0,)]
    assert elig_provider.connect() is elig
    assert transaction(
        lambda conn: group_exists_in(conn, "g-elig"), provider=elig_provider
    )


def _assert_fake_policy_group_context() -> None:
    """Self-check of ``FakePolicyClient``'s new permits and recorded context
    keys (task 1.5; design › D4, Cedar reference schema and policies):
    ``GroupQueue`` claim/assignment, ``GroupTarget`` (no permit beyond the
    admin blanket), ``AssignmentTarget`` via ``readAssignmentTarget``, the
    ``readProjectData`` group-queue permits, the ``has``-guards on omitted
    ``targetOwner``/``targetUserId`` context, and scripted deny/fail. Runs
    detached and passes the provider and client explicitly, so no seam or
    caller contextvar leaks."""
    from galaxy_common.auth import Caller, use_caller
    from galaxy_common.policy import authorize
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    check = FakeDSQL()
    provider: Any = FakeDSQLProvider(check)
    check.seed(
        "identity_customer_assignment",
        [
            {"user_id": "pm-member", "customer_key": "c-1"},
            {"user_id": "pm-outsider", "customer_key": "c-1"},
        ],
    )
    check.seed_user_group("g-1", "Connectivity PMs")
    check.seed_user_group("g-2", "Field Services")
    check.seed_user_group_member("g-1", "pm-member")
    check.seed_user_group_admin("g-2", "pm-member")
    check.seed(
        "identity_program_assignment",
        [
            {
                "program_manager_user_id": "pgm-1",
                "project_manager_user_id": "pm-member",
            }
        ],
    )

    client = FakePolicyClient()
    member = Caller(kind="user", subject="pm-member", roles=("customerProjectManager",))
    outsider = Caller(
        kind="user", subject="pm-outsider", roles=("customerProjectManager",)
    )
    admin = Caller(kind="user", subject="user-admin", roles=("admin",))
    pgm = Caller(kind="user", subject="pgm-1", roles=("programManager",))
    client_user = Caller(kind="client", subject="client-pm", roles=())

    # -- claim permit: memberGroups contains targetGroup (GroupQueue); the
    #    claim passes no targetUserGroups and no targetOwner --
    with use_caller(member):
        authorize(
            action="manageProjectAssignment",
            resource="GroupQueue",
            resource_id="proj-group",
            target_customer="c-1",
            provider=provider,
            vp_client=client,
            target_group="g-1",
            member_groups=["g-1"],
        )
    claim_ctx = client.calls[-1]["context"]
    assert claim_ctx["memberGroups"] == {"set": [{"string": "g-1"}]}
    assert claim_ctx["targetGroup"] == {"string": "g-1"}
    assert "targetUserGroups" not in claim_ctx
    assert "targetOwner" not in claim_ctx
    assert client.context_keys() == [
        "assignedCustomers",
        "memberGroups",
        "targetCustomer",
        "targetGroup",
    ], f"recorded claim context keys: {client.context_keys()!r}"

    # A non-member covering PM: memberGroups present but empty (sets are
    # present even when empty) → 403 by absence of the permit.
    with use_caller(outsider), pytest.raises(TmfApiError) as exc_info:
        authorize(
            action="manageProjectAssignment",
            resource="GroupQueue",
            resource_id="proj-group",
            target_customer="c-1",
            provider=provider,
            vp_client=client,
            target_group="g-1",
            member_groups=[],
        )
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION
    assert client.calls[-1]["context"]["memberGroups"] == {"set": []}

    # -- assignment permit: administeredGroups.contains(targetGroup) AND
    #    targetUserGroups.contains(targetGroup) --
    with use_caller(member):
        authorize(
            action="manageProjectAssignment",
            resource="GroupQueue",
            resource_id="proj-group2",
            target_customer="c-1",
            provider=provider,
            vp_client=client,
            target_group="g-2",
            member_groups=["g-1"],
            group_authority_scope=["g-2"],
            target_user_groups=["g-2"],
        )
    assign_ctx = client.calls[-1]["context"]
    assert assign_ctx["administeredGroups"] == {"set": [{"string": "g-2"}]}
    assert assign_ctx["targetUserGroups"] == {"set": [{"string": "g-2"}]}
    assert assign_ctx["memberGroups"] == {"set": [{"string": "g-1"}]}
    assert client.context_keys() == [
        "administeredGroups",
        "assignedCustomers",
        "memberGroups",
        "targetCustomer",
        "targetGroup",
        "targetUserGroups",
    ], f"recorded assignment context keys: {client.context_keys()!r}"

    # A target outside the owning group → 403 by absence.
    with use_caller(member), pytest.raises(TmfApiError) as exc_info:
        authorize(
            action="manageProjectAssignment",
            resource="GroupQueue",
            resource_id="proj-group2",
            target_customer="c-1",
            provider=provider,
            vp_client=client,
            target_group="g-2",
            member_groups=["g-1"],
            group_authority_scope=["g-2"],
            target_user_groups=["g-9"],
        )
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION

    # m-5834: a plain member's assign/transfer on a group-owned row passes
    # memberGroups containing targetGroup AND targetUserGroups present-even-empty
    # (and administeredGroups present-empty) — the claim permit's
    # ``!(context has targetUserGroups)`` guard keeps it off the claim leg and
    # the assignment leg fails administeredGroups → deny, not ALLOW.
    with use_caller(member), pytest.raises(TmfApiError) as exc_info:
        authorize(
            action="manageProjectAssignment",
            resource="GroupQueue",
            resource_id="proj-group",
            target_customer="c-1",
            provider=provider,
            vp_client=client,
            target_group="g-1",
            member_groups=["g-1"],
            group_authority_scope=[],
            target_user_groups=[],
        )
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION
    assert "targetUserGroups" in client.calls[-1]["context"]

    # -- GroupTarget: no permit beyond adminFullAccess --
    with use_caller(member), pytest.raises(TmfApiError) as exc_info:
        authorize(
            action="manageProjectAssignment",
            resource="GroupTarget",
            resource_id="g-1",
            provider=provider,
            vp_client=client,
        )
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION
    with use_caller(admin):
        authorize(
            action="manageProjectAssignment",
            resource="GroupTarget",
            resource_id="g-1",
            provider=provider,
            vp_client=client,
        )
    assert "memberGroups" not in client.calls[-1]["context"]
    assert "targetUserGroups" not in client.calls[-1]["context"]

    # -- readProjectData on GroupQueue: the named-group and collection forms --
    with use_caller(member):
        authorize(
            action="readProjectData",
            resource="GroupQueue",
            resource_id="g-1",
            provider=provider,
            vp_client=client,
            target_group="g-1",
            group_authority_scope=["g-2"],
            member_groups=["g-1"],
        )
        authorize(
            action="readProjectData",
            resource="GroupQueue",
            resource_id="collection",
            provider=provider,
            vp_client=client,
            group_authority_scope=["g-2"],
            member_groups=["g-1"],
        )
    with use_caller(outsider), pytest.raises(TmfApiError) as exc_info:
        authorize(
            action="readProjectData",
            resource="GroupQueue",
            resource_id="collection",
            provider=provider,
            vp_client=client,
            group_authority_scope=[],
            member_groups=[],
        )
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION
    with use_caller(outsider), pytest.raises(TmfApiError) as exc_info:
        authorize(
            action="readProjectData",
            resource="GroupQueue",
            resource_id="g-2",
            provider=provider,
            vp_client=client,
            target_group="g-2",
            group_authority_scope=[],
            member_groups=[],
        )
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION

    # -- readAssignmentTarget on AssignmentTarget: the group admin of the
    #    owning group may list eligible members; a plain member may not --
    with use_caller(member):
        authorize(
            action="readAssignmentTarget",
            resource="AssignmentTarget",
            resource_id="proj-group2",
            provider=provider,
            vp_client=client,
            target_group="g-2",
            group_authority_scope=["g-2"],
            member_groups=["g-1"],
        )
    assert client.context_keys() == [
        "administeredGroups",
        "assignedCustomers",
        "memberGroups",
        "targetGroup",
    ], f"recorded eligible-target context keys: {client.context_keys()!r}"
    with use_caller(member), pytest.raises(TmfApiError) as exc_info:
        authorize(
            action="readAssignmentTarget",
            resource="AssignmentTarget",
            resource_id="proj-group",
            provider=provider,
            vp_client=client,
            target_group="g-1",
            group_authority_scope=["g-2"],
            member_groups=["g-1"],
        )
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION

    # -- a Client principal gets no group context and is denied --
    with use_caller(client_user), pytest.raises(TmfApiError) as exc_info:
        authorize(
            action="manageProjectAssignment",
            resource="GroupQueue",
            resource_id="proj-group",
            provider=provider,
            vp_client=client,
            target_group="g-1",
            member_groups=["g-1"],
        )
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION
    assert "memberGroups" not in client.calls[-1]["context"]
    assert "targetGroup" not in client.calls[-1]["context"]
    with use_caller(client_user), pytest.raises(TmfApiError) as exc_info:
        authorize(
            action="readProjectData",
            resource="GroupQueue",
            resource_id="collection",
            provider=provider,
            vp_client=client,
            target_group="g-1",
            member_groups=["g-1"],
        )
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION
    assert "memberGroups" not in client.calls[-1]["context"]

    # -- has-guard: an omitted targetOwner on ProjectRecord is a deny by
    #    absence (not an evaluation error); with the owner context it allows --
    with use_caller(member), pytest.raises(TmfApiError) as exc_info:
        authorize(
            action="manageProjectAssignment",
            resource="ProjectRecord",
            resource_id="proj-person",
            target_customer="c-1",
            provider=provider,
            vp_client=client,
        )
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION
    assert "targetOwner" not in client.calls[-1]["context"]
    with use_caller(member):
        authorize(
            action="manageProjectAssignment",
            resource="ProjectRecord",
            resource_id="proj-person",
            target_customer="c-1",
            extra_context={"targetOwner": "pm-member"},
            provider=provider,
            vp_client=client,
        )
    assert client.calls[-1]["context"]["targetOwner"] == {"string": "pm-member"}

    # -- has-guard: an omitted targetUserId on ProjectAssignmentRule denies a
    #    PGM (group-target rule); with a supervised target it allows --
    with use_caller(pgm), pytest.raises(TmfApiError) as exc_info:
        authorize(
            action="manageProjectAssignment",
            resource="ProjectAssignmentRule",
            resource_id="rule-group",
            target_customer="c-1",
            provider=provider,
            vp_client=client,
            target_group="g-1",
        )
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION
    assert "targetUserId" not in client.calls[-1]["context"]
    with use_caller(pgm):
        authorize(
            action="manageProjectAssignment",
            resource="ProjectAssignmentRule",
            resource_id="rule-person",
            target_customer="c-1",
            extra_context={"targetUserId": "pm-member"},
            provider=provider,
            vp_client=client,
        )

    # -- defaults: the context is the delivered one and one directory read --
    before = len(check.executed)
    with use_caller(member):
        authorize(
            action="readProjectData",
            resource="ProjectCollection",
            provider=provider,
            vp_client=client,
        )
    default_sql = [sql for (sql, _params) in check.executed[before:]]
    assert len(default_sql) == 1, (
        f"default authorize issued extra directory reads: {default_sql!r}"
    )
    assert "memberGroups" not in client.calls[-1]["context"]
    assert "targetUserGroups" not in client.calls[-1]["context"]

    # -- scripted deny and scripted failure --
    deny_client = FakePolicyClient(decision="EXPLICIT_DENY")
    with use_caller(member), pytest.raises(TmfApiError) as exc_info:
        authorize(
            action="readProjectData",
            resource="ProjectCollection",
            provider=provider,
            vp_client=deny_client,
        )
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION
    fail_client = FakePolicyClient(raises=RuntimeError("vp down"))
    with use_caller(member), pytest.raises(TmfApiError) as exc_info:
        authorize(
            action="readProjectData",
            resource="ProjectCollection",
            provider=provider,
            vp_client=fail_client,
        )
    assert exc_info.value.reason == "PolicyServiceUnavailable"


def _assert_fake_directory_stub() -> None:
    """Self-check of the ``FakeDirectory`` stub (task 1.5; design › Test design
    hooks › Directory/policy fakes): scripted results, the ``group_queries``
    record for the zero-extra-query assertion, and ``fail_with`` for the
    fail-closed 503 cases."""
    directory = FakeDirectory()
    directory.memberships["pm-1"] = ["g-1"]
    directory.administered_groups["pm-1"] = ["g-2"]
    directory.groups["g-1"] = "Connectivity PMs"
    directory.groups["g-2"] = "Field Services"
    directory.display_labels["pm-1"] = "pm-1@example.internal"
    directory.user_group_names["pm-1"] = [("g-1", "Connectivity PMs")]
    directory.active_project_managers = {"pm-1"}
    directory.covers = {("pm-1", "c-1")}

    assert directory.member_group_ids("pm-1") == ["g-1"]
    assert directory.target_user_group_ids("pm-1") == ["g-1"]
    assert directory.group_authority_scope("pm-1") == (["g-1"], ["g-2"])
    assert directory.group_exists("g-1") is True
    assert directory.group_exists_in(None, "g-missing") is False
    assert directory.group_names(["g-1", "g-missing"]) == {"g-1": "Connectivity PMs"}
    assert directory.display_names(["pm-1"]) == {"pm-1": "pm-1@example.internal"}
    assert directory.group_names_for_users(["pm-1"]) == {
        "pm-1": [("g-1", "Connectivity PMs")]
    }
    assert directory.is_active_project_manager("pm-1") is True
    assert directory.covers_customer("pm-1", "c-1") is True
    assert directory.group_queries == [
        "member_group_ids",
        "target_user_group_ids",
        "group_authority_scope",
        "group_exists",
        "group_exists_in",
        "group_names",
        "group_names_for_users",
    ], f"recorded group queries: {directory.group_queries!r}"
    assert directory.any_group_query_ran is True
    directory.reset_calls()
    assert directory.group_queries == []
    assert directory.any_group_query_ran is False
    assert directory.display_names(["pm-1"]) == {"pm-1": "pm-1@example.internal"}
    assert directory.group_queries == [], "display_names is not a group-scope read"
    directory.fail_with = RuntimeError("directory down")
    with pytest.raises(RuntimeError, match="directory down"):
        directory.group_exists("g-1")


@pytest.fixture
def dsql() -> FakeDSQL:
    conn = FakeDSQL()
    # The delivered PM→customer assignment (the policy helper reads it at
    # decision time — ADR-0011).
    conn.seed(
        "identity_customer_assignment",
        [
            {"user_id": PM.subject, "customer_key": ASSIGNED_CUSTOMER},
            {"user_id": ORDER_OPERATIONS.subject, "customer_key": ASSIGNED_CUSTOMER},
        ],
    )
    deps.set_provider(FakeDSQLProvider(conn))
    _assert_fake_resolves_group_coverage()
    return conn


@pytest.fixture(scope="session", autouse=True)
def _new_fake_self_checks() -> None:
    """The task 1.5 fake self-checks (the new SQL vocabulary, the policy
    fake's group permits and context keys, the directory stub). They run once
    per session on detached connections, so the per-test ``dsql`` fixture stays
    cheap."""
    _assert_fake_answers_new_assignment_sql()
    _assert_fake_policy_group_context()
    _assert_fake_directory_stub()


@pytest.fixture
def publisher() -> FakePublisher:
    client = FakePublisher()
    deps.set_publisher(client)
    return client


@pytest.fixture
def order_client() -> FakeOrderClient:
    client = FakeOrderClient()
    deps.set_order_client(client)
    return client


@pytest.fixture(autouse=True)
def party_client() -> FakePartyClient:
    """The party-account resolution seam for every test (the projection's
    customer resolution — D12). Tests script ``resolved`` / ``fail_with``."""
    client = FakePartyClient()
    deps.set_party_client(client)
    return client


@pytest.fixture
def dedupe() -> FakeDynamoResource:
    client = FakeDynamoResource()
    deps.set_dedupe_client(client)
    return client


@pytest.fixture
def s3() -> FakeS3:
    """The S3 seam fake for the document handlers (add-project-documents-and-notes)."""
    client = FakeS3()
    deps.set_s3(client)
    return client


@pytest.fixture
def ssm() -> FakeSSM:
    """The SSM seam fake for the upload policy (default 25 MB + office/image/PDF
    allow-list). Tests script ``policy`` / ``fail_with``."""
    client = FakeSSM()
    deps.set_ssm(client)
    return client


@pytest.fixture
def seeded(dsql: Any) -> dict[str, Any]:
    """The seed data the document/note tests need (design › Test design hooks):
    project ``proj-1`` (customer ``c-1``) with sites ``site-a``/``site-b`` and
    two linked orders (one cancelled), plus project ``proj-2`` (customer
    ``c-2``) with ``site-x`` and an order — the belong-to rejection scenarios."""
    from datetime import UTC, datetime

    from galaxy_common import db

    from project_management import repository

    proj1 = str(uuid.uuid4())
    proj2 = str(uuid.uuid4())
    order1 = str(uuid.uuid4())  # inProgress (contributes required types)
    order2 = str(uuid.uuid4())  # cancelled (excluded from the status union)
    order3 = str(uuid.uuid4())  # proj-2's order

    def work(conn: Any) -> dict[str, str]:
        repository.insert_manual_project(
            conn,
            project_id=proj1,
            customer_external_id=ASSIGNED_CUSTOMER,
            name="Acme enterprise rollout",
            description=None,
        )
        repository.insert_manual_project(
            conn,
            project_id=proj2,
            customer_external_id=UNASSIGNED_CUSTOMER,
            name="Globex rollout",
            description=None,
        )
        site_a, _ = repository.find_or_create_site(
            conn,
            project_id=proj1,
            site_code="site-a",
            site_name="Site A",
            place_ref={"code": "site-a"},
        )
        site_b, _ = repository.find_or_create_site(
            conn,
            project_id=proj1,
            site_code="site-b",
            site_name="Site B",
            place_ref={"code": "site-b"},
        )
        site_x, _ = repository.find_or_create_site(
            conn,
            project_id=proj2,
            site_code="site-x",
            site_name="Site X",
            place_ref={"code": "site-x"},
        )
        repository.find_or_create_order(
            conn,
            project_id=proj1,
            order_id=order1,
            order_state="inProgress",
            requested_completion_date=datetime(2027, 3, 31, tzinfo=UTC),
        )
        repository.find_or_create_order(
            conn,
            project_id=proj1,
            order_id=order2,
            order_state="cancelled",
            requested_completion_date=None,
        )
        repository.find_or_create_order(
            conn,
            project_id=proj2,
            order_id=order3,
            order_state="inProgress",
            requested_completion_date=None,
        )
        return {
            "site_a": str(site_a["id"]),
            "site_b": str(site_b["id"]),
            "site_x": str(site_x["id"]),
        }

    ids = db.transaction(work, provider=deps.get_provider())
    return {
        "proj1": proj1,
        "proj2": proj2,
        "order1": order1,
        "order2": order2,
        "order3": order3,
        **ids,
    }


@pytest.fixture(scope="session")
def _moto_aws() -> Any:
    """One moto backend for the whole suite (a fresh ``mock_aws`` context per
    test costs ~50ms and dominated command-test runtime)."""
    from moto import mock_aws

    with mock_aws():
        yield


@pytest.fixture(autouse=True)
def moto_table(_moto_aws: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A moto-backed idempotency table for every test (the command handlers
    wrap their core in the delivered ``IdempotencyGateway``, which requires
    ``IDEMPOTENCY_TABLE_NAME`` and a real table). The moto backend is
    session-scoped; the table is recreated per test (~1ms) so each test starts
    empty."""
    import boto3

    monkeypatch.setenv("IDEMPOTENCY_TABLE_NAME", "galaxy-idempotency-test")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
    monkeypatch.setenv("POWERTOOLS_SERVICE_NAME", "galaxy-project-management-test")
    client = boto3.client("dynamodb", region_name="us-east-2")
    try:
        client.delete_table(TableName="galaxy-idempotency-test")
    except client.exceptions.ResourceNotFoundException:
        pass
    client.create_table(
        TableName="galaxy-idempotency-test",
        KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    yield "galaxy-idempotency-test"
