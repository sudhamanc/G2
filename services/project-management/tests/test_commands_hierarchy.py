"""Unit tests for the async command entry of the new rolloutGroup/release
commands (task 2.5, add-project-hierarchy-model; design › Handlers and
modules › Async command entry; threat-model TM-02/B3).

The delivered generic command envelope (``command_consumer.py`` — the SQS
consumer, ``CommandName`` vocabulary and ``_COMMAND_HANDLERS`` registry in
``commands.py``) is reused unchanged. These tests assert, for every new
rolloutGroup/release command:

- the command name is registered in the ``CommandName`` vocabulary and the
  ``_COMMAND_HANDLERS`` registry, with its envelope payload validated by the
  same closed REST body models the router uses;
- idempotency "over either the synchronous or the asynchronous command entry"
  per command — a duplicate under the same ``Idempotency-Key`` returns the
  original result (original status/body) and creates/transitions once, in both
  directions (REST first then async duplicate; async first then REST duplicate);
- **a key is never shared across commands** (review-focus item 1): replaying a
  group-create key against ``POST /release`` neither returns the group result
  nor skips the release;
- the same Cedar decision runs on every message (no internal-command shortcut);
  an unassigned principal is a permanent reject;
- the permanent-reject vs transient-redelivery classification: a closed-payload
  violation or a handler rejection is acked permanently (never retried), and a
  transient failure (policy-service outage) is a batch item failure (redelivery
  → DLQ after 5).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest
from conftest import ASSIGNED_CUSTOMER, PM, UNASSIGNED_CUSTOMER, FakePolicyClient
from galaxy_common import db
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from project_management import command_consumer, commands, deps, repository, router
from project_management.config import BASE_PATH

OUTBOX_TABLE = "project_outbox"
AUDIT_TABLE = "project_audit_record"

#: The nine new rolloutGroup/release commands (design › Handlers and modules ›
#: Async command entry; models.CommandName vocabulary).
HIERARCHY_COMMANDS = [
    "createRolloutGroup",
    "updateRolloutGroup",
    "assignRolloutGroupManager",
    "assignRolloutGroupSite",
    "removeRolloutGroupSite",
    "createRelease",
    "addReleaseSite",
    "removeReleaseSite",
    "releaseRelease",
]


class HierarchyPolicyClient(FakePolicyClient):
    """The conftest ``FakePolicyClient`` plus the ``manageRolloutGroup`` and
    ``manageRelease`` semantics: customer-scoped, an assigned PM or admin may
    manage; a Client or another role is implicit deny."""

    def _evaluate(
        self,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> str:
        if action.get("actionId") in ("manageRolloutGroup", "manageRelease"):
            if principal.get("entityType") != "User":
                return "IMPLICIT_DENY"
            roles = self._roles(entities)
            if "admin" in roles:
                return "ALLOW"
            if "customerProjectManager" not in roles:
                return "IMPLICIT_DENY"
            assigned = self._context_set(context, "assignedCustomers")
            target = (context.get("targetCustomer") or {}).get("string")
            return "ALLOW" if target in assigned else "IMPLICIT_DENY"
        return super()._evaluate(principal, action, resource, context, entities)


@pytest.fixture
def vp() -> HierarchyPolicyClient:
    """Override the conftest policy fake with the hierarchy-aware one."""
    client = HierarchyPolicyClient()
    deps.set_vp_client(client)
    return client


# --------------------------------------------------------------------------
# Helpers (envelope, HTTP through the delivered router, seed data)
# --------------------------------------------------------------------------


def _envelope(
    command: str,
    payload: dict[str, Any],
    *,
    key: str,
    principal: dict[str, Any] | None = None,
    correlation_id: str | None = "corr-async-hierarchy",
) -> dict[str, Any]:
    envelope: dict[str, Any] = {
        "command": command,
        "payload": payload,
        "idempotencyKey": key,
    }
    if correlation_id is not None:
        envelope["correlationId"] = correlation_id
    if principal is not None:
        envelope["principal"] = principal
    return envelope


def _pm_principal() -> dict[str, Any]:
    return {"sub": PM.subject, "roles": ["customerProjectManager"]}


def _sqs_event(body: Any, message_id: str = "m-1") -> dict[str, Any]:
    raw = body if isinstance(body, str) else json.dumps(body)
    return {
        "Records": [
            {
                "messageId": message_id,
                "body": raw,
                "attributes": {"approximateReceiveCount": "1"},
            }
        ]
    }


def _rest(
    method: str,
    path: str,
    body: Any,
    *,
    key: str,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    headers = {"Idempotency-Key": key}
    if correlation_id is not None:
        headers["X-Correlation-Id"] = correlation_id
    response: dict[str, Any] = router.handler(
        make_api_event(method=method, path=path, headers=headers, body=body),
        None,
    )
    return response


def _body(response: dict[str, Any]) -> dict[str, Any]:
    parsed: dict[str, Any] = json.loads(response["body"])
    return parsed


def _seed_project(
    *,
    customer: str = ASSIGNED_CUSTOMER,
    name: str = "Acme rollout",
) -> str:
    def work(conn: Any) -> str:
        row = repository.insert_manual_project(
            conn,
            project_id=str(uuid.uuid4()),
            customer_external_id=customer,
            name=name,
            description=None,
        )
        return str(row["id"])

    return db.transaction(work, provider=deps.get_provider())


def _seed_site(
    project_id: str,
    site_code: str,
    *,
    release_state: str = "unreleased",
    rollout_group_id: str | None = None,
) -> str:
    site_id = str(uuid.uuid4())

    def work(conn: Any) -> None:
        conn.execute(
            "INSERT INTO project_site (id, customer_project_id, site_code, "
            "site_name, place_ref, rolled_up_status, release_state, "
            "rollout_group_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (
                site_id,
                project_id,
                site_code,
                site_code.upper(),
                json.dumps({"code": site_code}),
                "pending",
                release_state,
                rollout_group_id,
            ),
        )

    db.transaction(work, provider=deps.get_provider())
    return site_id


def _seed_group(
    project_id: str,
    *,
    customer: str = ASSIGNED_CUSTOMER,
    name: str = "North sites",
    own_pm_user_id: str | None = None,
) -> str:
    group_id = str(uuid.uuid4())
    now = datetime(2027, 1, 5, 9, 0, tzinfo=UTC)

    def work(conn: Any) -> None:
        conn.execute(
            "INSERT INTO project_rollout_group (id, customer_project_id, "
            "customer_external_id, name, own_pm_user_id, created_at, "
            "updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (group_id, project_id, customer, name, own_pm_user_id, now, now),
        )

    db.transaction(work, provider=deps.get_provider())
    return group_id


def _seed_release(
    *,
    group_id: str,
    project_id: str,
    site_ids: list[str],
    state: str = "pending",
) -> str:
    release_id = str(uuid.uuid4())
    now = datetime(2027, 1, 7, 9, 0, tzinfo=UTC)

    def work(conn: Any) -> None:
        conn.execute(
            "INSERT INTO project_release (id, rollout_group_id, "
            "customer_project_id, state, released_at, created_at, updated_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (release_id, group_id, project_id, state, None, now, now),
        )
        for site_id in site_ids:
            conn.execute(
                "INSERT INTO project_release_site (release_id, site_id, "
                "created_at) VALUES (%s, %s, %s)",
                (release_id, site_id, now),
            )

    db.transaction(work, provider=deps.get_provider())
    return release_id


def _seed_pm_directory(dsql: Any, user_id: str, *, customer: str | None) -> None:
    """Seed the identity directory mirror: active user, PM role and optional
    customer assignment."""
    dsql.seed("identity_role", [{"id": "role-pm", "name": "customerProjectManager"}])
    dsql.seed("identity_user_role", [{"user_id": user_id, "role_id": "role-pm"}])
    dsql.seed("identity_user", [{"user_id": user_id, "status": "active"}])
    if customer is not None:
        dsql.seed(
            "identity_customer_assignment",
            [{"user_id": user_id, "customer_key": customer}],
        )


def _site_row_by_id(dsql: Any, site_id: str) -> dict[str, Any]:
    rows: list[dict[str, Any]] = dsql.tables.get("project_site", [])
    for row in rows:
        if str(row["id"]) == site_id:
            return row
    raise AssertionError(f"site {site_id} not seeded")


def _release_member_ids(dsql: Any, release_id: str) -> list[str]:
    return sorted(
        str(row["site_id"])
        for row in dsql.tables.get("project_release_site", [])
        if str(row["release_id"]) == release_id
    )


# --------------------------------------------------------------------------
# The command matrix (fresh seeded state per command)
# --------------------------------------------------------------------------


@dataclass
class _CommandCase:
    command: str
    method: str
    path: str
    payload: dict[str, Any]
    expected_status: int
    snapshot: Callable[[Any, Any], Any]
    check_body: Callable[[dict[str, Any], Any], None]

    @property
    def rest_body(self) -> dict[str, Any]:
        """The REST body for the operation: the envelope payload minus the
        path ``id`` (the REST operations take the id from the path)."""
        return {key: value for key, value in self.payload.items() if key != "id"}


def _build_case(command: str, dsql: Any) -> _CommandCase:
    """Seed fresh state for one execution of ``command`` and return its REST
    path, async payload and state snapshots."""
    project_id = _seed_project()

    if command == "createRolloutGroup":

        def check_body(body: dict[str, Any], _dsql: Any) -> None:
            row = _dsql.tables["project_rollout_group"][0]
            assert body["id"] == str(row["id"])
            assert body["name"] == "North sites"
            assert body["customerProjectId"] == project_id
            assert body["@type"] == "RolloutGroup"

        def snapshot(_dsql: Any, publisher: Any) -> Any:
            return (
                len(_dsql.tables.get("project_rollout_group", [])),
                len(_dsql.tables.get(OUTBOX_TABLE, [])),
                len(publisher.published),
            )

        return _CommandCase(
            command=command,
            method="POST",
            path=f"{BASE_PATH}/rolloutGroup",
            payload={"customerProjectId": project_id, "name": "North sites"},
            expected_status=201,
            snapshot=snapshot,
            check_body=check_body,
        )

    if command == "updateRolloutGroup":
        group_id = _seed_group(project_id, name="North sites")

        def check_body(body: dict[str, Any], _dsql: Any) -> None:
            assert body["id"] == group_id
            assert body["name"] == "Northern sites"
            assert _dsql.tables["project_rollout_group"][0]["name"] == "Northern sites"

        def snapshot(_dsql: Any, publisher: Any) -> Any:
            return (
                _dsql.tables["project_rollout_group"][0]["name"],
                len(_dsql.tables.get(OUTBOX_TABLE, [])),
                len(publisher.published),
            )

        return _CommandCase(
            command=command,
            method="PATCH",
            path=f"{BASE_PATH}/rolloutGroup/{group_id}",
            payload={"id": group_id, "name": "Northern sites"},
            expected_status=200,
            snapshot=snapshot,
            check_body=check_body,
        )

    if command == "assignRolloutGroupManager":
        group_id = _seed_group(project_id)
        _seed_pm_directory(dsql, "pm-2", customer=ASSIGNED_CUSTOMER)

        def check_body(body: dict[str, Any], _dsql: Any) -> None:
            assert body["id"] == group_id
            assert body["ownProjectManagerUserId"] == "pm-2"
            assert _dsql.tables["project_rollout_group"][0]["own_pm_user_id"] == "pm-2"

        def snapshot(_dsql: Any, publisher: Any) -> Any:
            return (
                _dsql.tables["project_rollout_group"][0]["own_pm_user_id"],
                len(_dsql.tables.get(OUTBOX_TABLE, [])),
                len(publisher.published),
            )

        return _CommandCase(
            command=command,
            method="POST",
            path=f"{BASE_PATH}/rolloutGroup/{group_id}/assignManager",
            payload={"id": group_id, "userId": "pm-2"},
            expected_status=200,
            snapshot=snapshot,
            check_body=check_body,
        )

    if command == "assignRolloutGroupSite":
        group_id = _seed_group(project_id)
        site_id = _seed_site(project_id, "site-a")

        def check_body(body: dict[str, Any], _dsql: Any) -> None:
            assert body["id"] == group_id
            assert [site["id"] for site in body["memberSites"]] == [site_id]
            assert _site_row_by_id(_dsql, site_id)["rollout_group_id"] == group_id

        def snapshot(_dsql: Any, publisher: Any) -> Any:
            return (
                _site_row_by_id(_dsql, site_id)["rollout_group_id"],
                len(_dsql.tables.get(OUTBOX_TABLE, [])),
                len(publisher.published),
            )

        return _CommandCase(
            command=command,
            method="POST",
            path=f"{BASE_PATH}/rolloutGroup/{group_id}/assignSite",
            payload={"id": group_id, "siteId": site_id},
            expected_status=200,
            snapshot=snapshot,
            check_body=check_body,
        )

    if command == "removeRolloutGroupSite":
        group_id = _seed_group(project_id)
        site_id = _seed_site(project_id, "site-a", rollout_group_id=group_id)

        def check_body(body: dict[str, Any], _dsql: Any) -> None:
            assert body["id"] == group_id
            assert body["memberSites"] == []
            assert _site_row_by_id(_dsql, site_id)["rollout_group_id"] is None

        def snapshot(_dsql: Any, publisher: Any) -> Any:
            return (
                _site_row_by_id(_dsql, site_id)["rollout_group_id"],
                len(_dsql.tables.get(OUTBOX_TABLE, [])),
                len(publisher.published),
            )

        return _CommandCase(
            command=command,
            method="POST",
            path=f"{BASE_PATH}/rolloutGroup/{group_id}/removeSite",
            payload={"id": group_id, "siteId": site_id},
            expected_status=200,
            snapshot=snapshot,
            check_body=check_body,
        )

    if command == "createRelease":
        group_id = _seed_group(project_id)
        site_a = _seed_site(project_id, "site-a", rollout_group_id=group_id)
        site_b = _seed_site(project_id, "site-b", rollout_group_id=group_id)

        def check_body(body: dict[str, Any], _dsql: Any) -> None:
            assert body["@type"] == "Release"
            assert body["state"] == "pending"
            assert body["rolloutGroupId"] == group_id
            assert {site["id"] for site in body["sites"]} == {site_a, site_b}
            assert body["id"] == str(_dsql.tables["project_release"][0]["id"])

        def snapshot(_dsql: Any, publisher: Any) -> Any:
            return (
                len(_dsql.tables.get("project_release", [])),
                len(_dsql.tables.get("project_release_site", [])),
                len(_dsql.tables.get(OUTBOX_TABLE, [])),
                len(publisher.published),
            )

        return _CommandCase(
            command=command,
            method="POST",
            path=f"{BASE_PATH}/release",
            payload={"rolloutGroupId": group_id, "siteIds": [site_a, site_b]},
            expected_status=201,
            snapshot=snapshot,
            check_body=check_body,
        )

    if command == "addReleaseSite":
        group_id = _seed_group(project_id)
        site_a = _seed_site(project_id, "site-a", rollout_group_id=group_id)
        site_b = _seed_site(project_id, "site-b", rollout_group_id=group_id)
        release_id = _seed_release(
            group_id=group_id, project_id=project_id, site_ids=[site_a]
        )

        def check_body(body: dict[str, Any], _dsql: Any) -> None:
            assert body["id"] == release_id
            assert sorted(site["id"] for site in body["sites"]) == sorted(
                [site_a, site_b]
            )
            assert _release_member_ids(_dsql, release_id) == sorted([site_a, site_b])

        def snapshot(_dsql: Any, publisher: Any) -> Any:
            return (
                _release_member_ids(_dsql, release_id),
                len(_dsql.tables.get(OUTBOX_TABLE, [])),
                len(publisher.published),
            )

        return _CommandCase(
            command=command,
            method="POST",
            path=f"{BASE_PATH}/release/{release_id}/addSite",
            payload={"id": release_id, "siteId": site_b},
            expected_status=200,
            snapshot=snapshot,
            check_body=check_body,
        )

    if command == "removeReleaseSite":
        group_id = _seed_group(project_id)
        site_a = _seed_site(project_id, "site-a", rollout_group_id=group_id)
        site_b = _seed_site(project_id, "site-b", rollout_group_id=group_id)
        release_id = _seed_release(
            group_id=group_id, project_id=project_id, site_ids=[site_a, site_b]
        )

        def check_body(body: dict[str, Any], _dsql: Any) -> None:
            assert body["id"] == release_id
            assert [site["id"] for site in body["sites"]] == [site_b]
            assert _release_member_ids(_dsql, release_id) == [site_b]

        def snapshot(_dsql: Any, publisher: Any) -> Any:
            return (
                _release_member_ids(_dsql, release_id),
                len(_dsql.tables.get(OUTBOX_TABLE, [])),
                len(publisher.published),
            )

        return _CommandCase(
            command=command,
            method="POST",
            path=f"{BASE_PATH}/release/{release_id}/removeSite",
            payload={"id": release_id, "siteId": site_a},
            expected_status=200,
            snapshot=snapshot,
            check_body=check_body,
        )

    if command == "releaseRelease":
        group_id = _seed_group(project_id)
        site_a = _seed_site(project_id, "site-a", rollout_group_id=group_id)
        release_id = _seed_release(
            group_id=group_id, project_id=project_id, site_ids=[site_a]
        )

        def check_body(body: dict[str, Any], _dsql: Any) -> None:
            assert body["id"] == release_id
            assert body["state"] == "released"
            assert [site["releaseState"] for site in body["sites"]] == ["released"]
            assert _dsql.tables["project_release"][0]["state"] == "released"
            assert _site_row_by_id(_dsql, site_a)["release_state"] == "released"

        def snapshot(_dsql: Any, publisher: Any) -> Any:
            return (
                _dsql.tables["project_release"][0]["state"],
                _site_row_by_id(_dsql, site_a)["release_state"],
                len(_dsql.tables.get(AUDIT_TABLE, [])),
                len(_dsql.tables.get(OUTBOX_TABLE, [])),
                len(publisher.published),
            )

        return _CommandCase(
            command=command,
            method="POST",
            path=f"{BASE_PATH}/release/{release_id}/release",
            payload={"id": release_id},
            expected_status=200,
            snapshot=snapshot,
            check_body=check_body,
        )

    raise AssertionError(f"unhandled command {command}")


# --------------------------------------------------------------------------
# Registration (CommandName vocabulary + _COMMAND_HANDLERS)
# --------------------------------------------------------------------------


def test_project_management__async_command_entry__hierarchy_commands_are_registered() -> (
    None
):
    """TM-02: every new rolloutGroup/release command is in the CommandName
    vocabulary (parse_envelope accepts it) and the _COMMAND_HANDLERS registry."""
    for command in HIERARCHY_COMMANDS:
        assert command in commands._COMMAND_HANDLERS
        envelope = commands.parse_envelope(
            _envelope(command, {}, key="k-register", principal=_pm_principal())
        )
        assert envelope.command == command


# --------------------------------------------------------------------------
# Dual command entry idempotency, per command
# --------------------------------------------------------------------------


@pytest.mark.parametrize("command", HIERARCHY_COMMANDS)
def test_project_management__dual_command_entry__rest_then_async_duplicate_is_idempotent(
    command: str,
    as_caller: Any,
    vp: HierarchyPolicyClient,
    dsql: Any,
    publisher: Any,
) -> None:
    """Spec "Duplicate group creation is idempotent" / "Duplicate release
    command is idempotent" — over either entry. A REST submission then the same
    command/key through the async envelope is a duplicate: no second side
    effect and no second event."""
    case = _build_case(command, dsql)
    key = "k-rest-then-async"
    as_caller(PM)

    first = _rest(case.method, case.path, case.rest_body, key=key)
    assert first["statusCode"] == case.expected_status
    case.check_body(_body(first), dsql)
    before = case.snapshot(dsql, publisher)

    outcome, _ = commands.execute_command(
        commands.parse_envelope(
            _envelope(case.command, case.payload, key=key, principal=_pm_principal())
        )
    )
    assert outcome == "duplicate"
    assert case.snapshot(dsql, publisher) == before


@pytest.mark.parametrize("command", HIERARCHY_COMMANDS)
def test_project_management__dual_command_entry__async_then_rest_duplicate_returns_original_result(
    command: str,
    as_caller: Any,
    vp: HierarchyPolicyClient,
    dsql: Any,
    publisher: Any,
) -> None:
    """Spec "over either the synchronous or the asynchronous command entry":
    the async envelope executes the command once; the same command/key replayed
    through REST returns the original status/body and repeats no side effect."""
    case = _build_case(command, dsql)
    key = "k-async-then-rest"
    before = case.snapshot(dsql, publisher)

    response = command_consumer.handler(
        _sqs_event(
            _envelope(case.command, case.payload, key=key, principal=_pm_principal())
        ),
        None,
    )
    assert response == {"batchItemFailures": []}
    after = case.snapshot(dsql, publisher)
    assert after != before  # the async entry executed the command once

    as_caller(PM)
    duplicate = _rest(case.method, case.path, case.rest_body, key=key)
    assert duplicate["statusCode"] == case.expected_status
    case.check_body(_body(duplicate), dsql)
    assert case.snapshot(dsql, publisher) == after


def test_project_management__dual_command_entry__idempotency_key_is_never_shared_across_commands(
    as_caller: Any,
    vp: HierarchyPolicyClient,
    dsql: Any,
    publisher: Any,
) -> None:
    """Review-focus item 1: a key is never shared across commands. Replaying a
    group-create key against POST /release neither returns the group result nor
    skips the release — on both entries."""
    project_id = _seed_project()
    group_id = _seed_group(project_id)
    site_a = _seed_site(project_id, "site-a", rollout_group_id=group_id)

    shared_key = "k-shared-across-commands"
    as_caller(PM)
    created_group = _rest(
        "POST",
        f"{BASE_PATH}/rolloutGroup",
        {"customerProjectId": project_id, "name": "North sites"},
        key=shared_key,
    )
    assert created_group["statusCode"] == 201
    group_body = _body(created_group)

    # Same key, different command through REST: executes the release.
    created_release = _rest(
        "POST",
        f"{BASE_PATH}/release",
        {"rolloutGroupId": group_id, "siteIds": [site_a]},
        key=shared_key,
    )
    assert created_release["statusCode"] == 201
    release_body = _body(created_release)
    assert release_body["id"] != group_body["id"]
    assert "name" not in release_body
    assert release_body["state"] == "pending"
    assert release_body["rolloutGroupId"] == group_id
    assert len(dsql.tables.get("project_release", [])) == 1

    # Same key through the async entry for a different command is processed,
    # not treated as a duplicate of the group creation.
    async_key = "k-shared-async"
    group_async_ack = command_consumer.handler(
        _sqs_event(
            _envelope(
                "createRolloutGroup",
                {"customerProjectId": project_id, "name": "South sites"},
                key=async_key,
                principal=_pm_principal(),
            )
        ),
        None,
    )
    assert group_async_ack == {"batchItemFailures": []}
    south_group_id = str(dsql.tables["project_rollout_group"][-1]["id"])
    site_b = _seed_site(project_id, "site-b", rollout_group_id=south_group_id)
    outcome, _ = commands.execute_command(
        commands.parse_envelope(
            _envelope(
                "createRelease",
                {"rolloutGroupId": south_group_id, "siteIds": [site_b]},
                key=async_key,
                principal=_pm_principal(),
            )
        )
    )
    assert outcome == "processed"
    assert len(dsql.tables.get("project_release", [])) == 2

    # An async group-create key replayed against the REST release command also
    # executes the release (the record keys are distinct per command).
    async_rest_key = "k-async-group-then-rest-release"
    west_ack = command_consumer.handler(
        _sqs_event(
            _envelope(
                "createRolloutGroup",
                {"customerProjectId": project_id, "name": "West sites"},
                key=async_rest_key,
                principal=_pm_principal(),
            )
        ),
        None,
    )
    assert west_ack == {"batchItemFailures": []}
    west_group_id = str(dsql.tables["project_rollout_group"][-1]["id"])
    site_c = _seed_site(project_id, "site-c", rollout_group_id=west_group_id)
    rest_release = _rest(
        "POST",
        f"{BASE_PATH}/release",
        {"rolloutGroupId": west_group_id, "siteIds": [site_c]},
        key=async_rest_key,
    )
    assert rest_release["statusCode"] == 201
    assert _body(rest_release)["state"] == "pending"
    assert len(dsql.tables.get("project_release", [])) == 3


# --------------------------------------------------------------------------
# The same Cedar decision on every message
# --------------------------------------------------------------------------


def test_project_management__async_command_entry__cedar_decision_runs_on_every_message(
    as_caller: Any,
    vp: HierarchyPolicyClient,
    dsql: Any,
    publisher: Any,
) -> None:
    """R9/TM-02: the async command consumer makes the same Cedar decision the
    REST path makes on every message — manageRolloutGroup for group commands and
    manageRelease for release commands."""
    project_id = _seed_project()
    group_id = _seed_group(project_id)
    site_a = _seed_site(project_id, "site-a", rollout_group_id=group_id)

    vp.calls.clear()
    group_response = command_consumer.handler(
        _sqs_event(
            _envelope(
                "createRolloutGroup",
                {"customerProjectId": project_id, "name": "North sites"},
                key="k-cedar-group",
                principal=_pm_principal(),
            )
        ),
        None,
    )
    assert group_response == {"batchItemFailures": []}
    assert vp.calls, "the Cedar decision must run on every message"
    assert vp.calls[-1]["action"]["actionId"] == "manageRolloutGroup"
    assert len(dsql.tables.get("project_rollout_group", [])) == 2

    vp.calls.clear()
    release_response = command_consumer.handler(
        _sqs_event(
            _envelope(
                "createRelease",
                {"rolloutGroupId": group_id, "siteIds": [site_a]},
                key="k-cedar-release",
                principal=_pm_principal(),
            )
        ),
        None,
    )
    assert release_response == {"batchItemFailures": []}
    assert vp.calls, "the Cedar decision must run on every message"
    assert vp.calls[-1]["action"]["actionId"] == "manageRelease"
    assert len(dsql.tables.get("project_release", [])) == 1


def test_project_management__async_command_entry__cedar_denial_is_permanent_ack(
    vp: HierarchyPolicyClient,
    dsql: Any,
    publisher: Any,
) -> None:
    """R9: an unassigned principal is denied by the same Cedar decision on the
    async entry — a permanent reject (acked), no group and no event."""
    project_id = _seed_project()
    response = command_consumer.handler(
        _sqs_event(
            _envelope(
                "createRolloutGroup",
                {"customerProjectId": project_id, "name": "North sites"},
                key="k-cedar-denied",
                principal={
                    "sub": "user-attacker",
                    "roles": ["customerProjectManager"],
                },
            )
        ),
        None,
    )
    assert response == {"batchItemFailures": []}
    assert vp.calls, "the Cedar decision must run on every message"
    assert vp.calls[-1]["action"]["actionId"] == "manageRolloutGroup"
    assert dsql.tables.get("project_rollout_group", []) == []
    assert publisher.published == []


# --------------------------------------------------------------------------
# Permanent reject (acked) vs transient failure (redelivered → DLQ)
# --------------------------------------------------------------------------


def test_project_management__async_command_entry__closed_payload_and_id_violations_are_permanent_acks(
    dsql: Any,
    vp: HierarchyPolicyClient,
    publisher: Any,
) -> None:
    """TM-02/T1: the envelope payload is validated by the same closed REST body
    models the router uses. A closed-payload violation or a malformed/extra id
    is a permanent 400-class reject — acked, never executed, nothing written."""
    project_id = _seed_project()
    group_id = _seed_group(project_id)
    site_a = _seed_site(project_id, "site-a", rollout_group_id=group_id)
    release_id = _seed_release(
        group_id=group_id, project_id=project_id, site_ids=[site_a]
    )

    cases: list[tuple[str, dict[str, Any]]] = [
        ("createRolloutGroup", {"customerProjectId": project_id, "name": "   "}),
        (
            "createRolloutGroup",
            {
                "customerProjectId": project_id,
                "name": "North sites",
                "ownProjectManagerUserId": "user-pm",
            },
        ),
        (
            "updateRolloutGroup",
            {
                "id": group_id,
                "name": "Northern sites",
                "customerProjectId": project_id,
            },
        ),
        ("updateRolloutGroup", {"id": "not-a-uuid", "name": "Northern sites"}),
        ("updateRolloutGroup", {"id": group_id}),
        (
            "assignRolloutGroupManager",
            {"id": group_id, "userId": "pm-2", "extra": True},
        ),
        (
            "assignRolloutGroupSite",
            {"id": group_id, "siteId": site_a, "extra": True},
        ),
        (
            "removeRolloutGroupSite",
            {"id": group_id, "siteId": site_a, "extra": True},
        ),
        ("createRelease", {"rolloutGroupId": group_id, "siteIds": []}),
        (
            "createRelease",
            {"rolloutGroupId": group_id, "siteIds": [site_a], "state": "released"},
        ),
        ("addReleaseSite", {"id": release_id, "siteId": site_a, "extra": True}),
        ("removeReleaseSite", {"id": release_id, "siteId": site_a, "extra": True}),
        ("releaseRelease", {"id": release_id, "extra": True}),
        ("releaseRelease", {"id": "not-a-uuid"}),
    ]
    before = (
        len(dsql.tables.get("project_rollout_group", [])),
        len(dsql.tables.get("project_release", [])),
        len(dsql.tables.get("project_release_site", [])),
        dsql.tables["project_rollout_group"][0]["name"],
        dsql.tables["project_rollout_group"][0]["own_pm_user_id"],
        _site_row_by_id(dsql, site_a)["rollout_group_id"],
        _site_row_by_id(dsql, site_a)["release_state"],
        len(publisher.published),
    )

    for index, (command, payload) in enumerate(cases):
        # Direct async execution raises the boundary's 400-class error (not an
        # unregistered-command failure).
        with pytest.raises(TmfApiError) as exc_info:
            commands.execute_command(
                commands.parse_envelope(
                    _envelope(
                        command,
                        payload,
                        key=f"k-bad-direct-{index}",
                        principal=_pm_principal(),
                    )
                )
            )
        assert exc_info.value.kind is TmfErrorKind.VALIDATION
        assert "unknown command" not in (exc_info.value.message or "")

        # The consumer acks a permanent reject (never retries it into a double
        # effect).
        response = command_consumer.handler(
            _sqs_event(
                _envelope(
                    command,
                    payload,
                    key=f"k-bad-ack-{index}",
                    principal=_pm_principal(),
                ),
                message_id=f"m-bad-{index}",
            ),
            None,
        )
        assert response == {"batchItemFailures": []}

    after = (
        len(dsql.tables.get("project_rollout_group", [])),
        len(dsql.tables.get("project_release", [])),
        len(dsql.tables.get("project_release_site", [])),
        dsql.tables["project_rollout_group"][0]["name"],
        dsql.tables["project_rollout_group"][0]["own_pm_user_id"],
        _site_row_by_id(dsql, site_a)["rollout_group_id"],
        _site_row_by_id(dsql, site_a)["release_state"],
        len(publisher.published),
    )
    assert after == before


def test_project_management__async_command_entry__handler_rejection_is_permanent_ack(
    dsql: Any,
    vp: HierarchyPolicyClient,
    publisher: Any,
) -> None:
    """A business rejection through the async entry (a group manager not
    assigned to the customer → 400) is a permanent reject: acked, the group
    unchanged, no event."""
    project_id = _seed_project()
    group_id = _seed_group(project_id)
    _seed_pm_directory(dsql, "pm-3", customer=UNASSIGNED_CUSTOMER)

    response = command_consumer.handler(
        _sqs_event(
            _envelope(
                "assignRolloutGroupManager",
                {"id": group_id, "userId": "pm-3"},
                key="k-handler-reject",
                principal=_pm_principal(),
            )
        ),
        None,
    )
    assert response == {"batchItemFailures": []}
    assert dsql.tables["project_rollout_group"][0]["own_pm_user_id"] is None
    assert dsql.tables.get(OUTBOX_TABLE, []) == []
    assert publisher.published == []


def test_project_management__async_command_entry__transient_failure_is_redelivered_to_dlq(
    dsql: Any,
    publisher: Any,
) -> None:
    """R9/D6: a transient failure (policy service unavailable → 503) is raised
    for SQS redelivery (batch item failure → DLQ after 5) and writes nothing."""
    project_id = _seed_project()
    deps.set_vp_client(HierarchyPolicyClient(raises=RuntimeError("vp down")))
    envelope = _envelope(
        "createRolloutGroup",
        {"customerProjectId": project_id, "name": "North sites"},
        key="k-transient",
        principal=_pm_principal(),
    )

    with pytest.raises(TmfApiError) as exc_info:
        commands.execute_command(commands.parse_envelope(envelope))
    assert exc_info.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert exc_info.value.reason == "PolicyServiceUnavailable"

    response = command_consumer.handler(
        _sqs_event(envelope, message_id="m-transient"), None
    )
    assert response == {"batchItemFailures": [{"itemIdentifier": "m-transient"}]}
    assert dsql.tables.get("project_rollout_group", []) == []
    assert publisher.published == []
