"""Unit tests for the rollout-group domain and REST handlers (task 2.1,
add-project-hierarchy-model; design › Handlers and modules; threat-model
E1/I1).

Covers the project-management spec scenarios for rollout groups:

- a rollout group is created and listed (with ``X-Total-Count`` and
  ``X-Result-Count``) and readable by id;
- a group is renamed, and a non-patchable key is refused 400;
- a group gets its own project manager (active PM assigned to the project's
  customer), a non-customer PM and a non-PM are refused 400 with the manager
  unchanged, and the own PM can be cleared;
- an empty, missing or **whitespace-only** name is refused 400 with no group
  created (review-focus item 2);
- an unreleased site is assigned and removed; a site already in another group
  is refused 400 naming the site; removing a released site is refused 409
  ``SiteReleased``;
- duplicate creation under the same ``Idempotency-Key`` is idempotent;
- an unassigned customer is refused 403, a request with no token 401, a policy
  service outage 503 with no group created;
- exactly one ``RolloutGroupCreateEvent`` / ``RolloutGroupStateChangeEvent``
  per change via the transactional outbox, and nothing for a rejected or
  duplicate command.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from conftest import (
    ADMIN,
    ASSIGNED_CUSTOMER,
    PM,
    UNASSIGNED_CUSTOMER,
    FakePolicyClient,
)
from galaxy_common import db
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from project_management import deps, repository, router
from project_management.config import BASE_PATH

#: The create/state-change event types (contracts/asyncapi/project-management.yaml).
GROUP_CREATE_TYPE = "galaxy.project-management.RolloutGroupCreateEvent"
GROUP_STATE_CHANGE_TYPE = "galaxy.project-management.RolloutGroupStateChangeEvent"

#: The outbox table the PM component writes (events.OUTBOX_TABLE).
OUTBOX_TABLE = "project_outbox"
AUDIT_TABLE = "project_audit_record"


class GroupPolicyClient(FakePolicyClient):
    """The conftest ``FakePolicyClient`` plus the ``manageRolloutGroup``
    semantics (customer-scoped: an assigned PM or admin; a Client or another
    role is an implicit deny)."""

    def _evaluate(
        self,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> str:
        if action.get("actionId") == "manageRolloutGroup":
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
def vp() -> GroupPolicyClient:
    """Override the conftest policy fake with the rollout-group aware one."""
    client = GroupPolicyClient()
    deps.set_vp_client(client)
    return client


# --------------------------------------------------------------------------
# Helpers (seed data + HTTP calls through the delivered router)
# --------------------------------------------------------------------------


def _url(path: str) -> str:
    return f"{BASE_PATH}{path}"


def _headers(key: str | None, correlation_id: str | None) -> dict[str, str]:
    headers: dict[str, str] = {}
    if key is not None:
        headers["Idempotency-Key"] = key
    if correlation_id is not None:
        headers["X-Correlation-Id"] = correlation_id
    return headers


def _post(
    path: str,
    body: Any,
    *,
    key: str | None = "k-1",
    correlation_id: str | None = None,
) -> dict[str, Any]:
    return router.handler(
        make_api_event(
            method="POST",
            path=_url(path),
            headers=_headers(key, correlation_id),
            body=body,
        ),
        None,
    )


def _patch(
    path: str,
    body: Any,
    *,
    key: str | None = "k-1",
    correlation_id: str | None = None,
) -> dict[str, Any]:
    return router.handler(
        make_api_event(
            method="PATCH",
            path=_url(path),
            headers=_headers(key, correlation_id),
            body=body,
        ),
        None,
    )


def _get(
    path: str,
    *,
    query: str = "",
    correlation_id: str | None = None,
) -> dict[str, Any]:
    return router.handler(
        make_api_event(
            method="GET",
            path=_url(path),
            headers=_headers(None, correlation_id),
            query_string=query,
        ),
        None,
    )


def _body(response: dict[str, Any]) -> dict[str, Any]:
    parsed: dict[str, Any] = json.loads(response["body"])
    return parsed


def _outbox(dsql: Any) -> list[dict[str, Any]]:
    return list(dsql.tables.get(OUTBOX_TABLE, []))


def _audit_rows(dsql: Any) -> list[dict[str, Any]]:
    return list(dsql.tables.get(AUDIT_TABLE, []))


def _seed_project(
    dsql: Any,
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
    dsql: Any,
    project_id: str,
    site_code: str,
    *,
    site_name: str | None = None,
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
                site_name or site_code.upper(),
                json.dumps({"code": site_code}),
                "pending",
                release_state,
                rollout_group_id,
            ),
        )

    db.transaction(work, provider=deps.get_provider())
    return site_id


def _seed_group(
    dsql: Any,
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


def _seed_project_manager(
    dsql: Any,
    user_id: str,
    *,
    customer: str | None = None,
    has_role: bool = True,
    status: str = "active",
) -> None:
    """Seed the identity directory mirror for one user: active user, the
    project-manager role hold and an optional customer assignment."""
    if has_role:
        dsql.seed(
            "identity_role", [{"id": "role-pm", "name": "customerProjectManager"}]
        )
        dsql.seed(
            "identity_user_role",
            [{"user_id": user_id, "role_id": "role-pm"}],
        )
    dsql.seed("identity_user", [{"user_id": user_id, "status": status}])
    if customer is not None:
        dsql.seed(
            "identity_customer_assignment",
            [{"user_id": user_id, "customer_key": customer}],
        )


# --------------------------------------------------------------------------
# Create / list / get
# --------------------------------------------------------------------------


def test_project_management__rollout_groups__create_and_list(
    as_caller: Any, vp: GroupPolicyClient, dsql: Any, publisher: Any
) -> None:
    """Spec "A rollout group is created and listed": 201 with the resource,
    readable by id and listed by project with X-Total-Count/X-Result-Count."""
    project_id = _seed_project(dsql)
    as_caller(PM)

    created = _post(
        "/rolloutGroup",
        {"customerProjectId": project_id, "name": "North sites"},
        key="k-create-1",
        correlation_id="corr-group-create",
    )
    assert created["statusCode"] == 201
    group = _body(created)
    group_id = group["id"]
    assert group["@type"] == "RolloutGroup"
    assert group["href"] == f"{BASE_PATH}/rolloutGroup/{group_id}"
    assert group["name"] == "North sites"
    assert group["customerProjectId"] == project_id
    assert group["customerExternalId"] == ASSIGNED_CUSTOMER
    assert group["ownProjectManagerUserId"] is None
    assert group["memberSites"] == []
    lowered_headers = {key.lower(): value for key, value in created["headers"].items()}
    assert lowered_headers["location"] == f"{BASE_PATH}/rolloutGroup/{group_id}"

    # Exactly one RolloutGroupCreateEvent in the transactional outbox,
    # published once, with the resource body and a populated correlation id.
    assert len(_outbox(dsql)) == 1
    assert len(publisher.published) == 1
    envelope = publisher.published[0]
    assert envelope["type"] == GROUP_CREATE_TYPE
    assert envelope["subject"] == group_id
    assert envelope["correlationid"] == "corr-group-create"
    assert "orderid" not in envelope
    assert envelope["id"] == envelope["data"]["eventId"]
    assert envelope["data"]["event"]["rolloutGroup"]["id"] == group_id
    assert envelope["data"]["event"]["rolloutGroup"]["name"] == "North sites"

    # Readable by id.
    fetched = _get(f"/rolloutGroup/{group_id}")
    assert fetched["statusCode"] == 200
    assert _body(fetched)["name"] == "North sites"

    # Listed when filtering by the owning project, with paging headers.
    listed = _get("/rolloutGroup", query=f"customerProjectId={project_id}")
    assert listed["statusCode"] == 200
    headers = {key.lower(): value for key, value in listed["headers"].items()}
    assert headers["x-total-count"] == "1"
    assert headers["x-result-count"] == "1"
    items = json.loads(listed["body"])
    assert [item["id"] for item in items] == [group_id]


def test_project_management__rollout_groups__list_row_filtered_to_assigned_customer(
    as_caller: Any, vp: GroupPolicyClient, dsql: Any, publisher: Any
) -> None:
    """A PM sees only groups of assigned customers' projects."""
    own_project = _seed_project(dsql)
    other_project = _seed_project(dsql, customer=UNASSIGNED_CUSTOMER, name="Other")
    _seed_group(dsql, own_project, name="Mine")
    _seed_group(dsql, other_project, customer=UNASSIGNED_CUSTOMER, name="Theirs")

    as_caller(PM)
    listed = _get("/rolloutGroup")
    assert listed["statusCode"] == 200
    items = json.loads(listed["body"])
    assert [item["name"] for item in items] == ["Mine"]
    headers = {key.lower(): value for key, value in listed["headers"].items()}
    assert headers["x-total-count"] == "1"
    assert headers["x-result-count"] == "1"


def test_project_management__rollout_groups__unknown_group_is_404(
    as_caller: Any, vp: GroupPolicyClient, dsql: Any, publisher: Any
) -> None:
    as_caller(PM)
    missing = str(uuid.uuid4())
    response = _get(f"/rolloutGroup/{missing}")
    assert response["statusCode"] == 404
    assert _body(response)["reason"] == "NotFound"
    assert missing in _body(response)["message"]


def test_project_management__rollout_groups__empty_missing_or_whitespace_name_rejected(
    as_caller: Any, vp: GroupPolicyClient, dsql: Any, publisher: Any
) -> None:
    """Spec "A group with an empty name is rejected" + review-focus item 2:
    an empty, missing or whitespace-only name is a 400 with no group created."""
    project_id = _seed_project(dsql)
    as_caller(PM)

    for index, body in enumerate(
        [
            {"customerProjectId": project_id, "name": ""},
            {"customerProjectId": project_id},
            {"customerProjectId": project_id, "name": "   "},
            {"customerProjectId": project_id, "name": "\t\n "},
        ]
    ):
        response = _post("/rolloutGroup", body, key=f"k-bad-name-{index}")
        assert response["statusCode"] == 400
        assert _body(response)["reason"] == "InvalidInput"
        assert _outbox(dsql) == []
        assert publisher.published == []

    assert dsql.tables.get("project_rollout_group", []) == []


def test_project_management__rollout_groups__create_unknown_project_is_400(
    as_caller: Any, vp: GroupPolicyClient, dsql: Any, publisher: Any
) -> None:
    as_caller(PM)
    response = _post(
        "/rolloutGroup",
        {"customerProjectId": str(uuid.uuid4()), "name": "North sites"},
        key="k-unknown-project",
    )
    assert response["statusCode"] == 400
    assert "customerProjectId" in _body(response)["message"]
    assert _outbox(dsql) == []
    assert publisher.published == []


# --------------------------------------------------------------------------
# Rename (PATCH)
# --------------------------------------------------------------------------


def test_project_management__rollout_groups__rename_publishes_one_state_change_event(
    as_caller: Any, vp: GroupPolicyClient, dsql: Any, publisher: Any
) -> None:
    """Spec "A rollout group is renamed": 200, new name, exactly one
    RolloutGroupStateChangeEvent carrying the new name."""
    project_id = _seed_project(dsql)
    group_id = _seed_group(dsql, project_id, name="North sites")
    as_caller(PM)

    response = _patch(
        f"/rolloutGroup/{group_id}",
        {"name": "Northern sites"},
        key="k-rename-1",
        correlation_id="corr-group-rename",
    )
    assert response["statusCode"] == 200
    body = _body(response)
    assert body["name"] == "Northern sites"
    assert body["id"] == group_id
    assert dsql.tables["project_rollout_group"][0]["name"] == "Northern sites"

    assert len(_outbox(dsql)) == 1
    assert len(publisher.published) == 1
    envelope = publisher.published[0]
    assert envelope["type"] == GROUP_STATE_CHANGE_TYPE
    assert envelope["subject"] == group_id
    assert envelope["correlationid"] == "corr-group-rename"
    assert "orderid" not in envelope
    assert envelope["data"]["event"]["rolloutGroup"] == {
        "id": group_id,
        "name": "Northern sites",
    }


def test_project_management__rollout_groups__rename_non_patchable_key_or_null_rejected(
    as_caller: Any, vp: GroupPolicyClient, dsql: Any, publisher: Any
) -> None:
    """The patch body is closed against ``{name}``; a non-patchable key, a
    null name or a blank name is a 400 and the group is unchanged."""
    project_id = _seed_project(dsql)
    group_id = _seed_group(dsql, project_id, name="North sites")
    as_caller(PM)

    for index, body in enumerate(
        [
            {"customerProjectId": project_id},
            {"ownProjectManagerUserId": "pm-2"},
            {"name": None},
            {"name": "  "},
            {},
        ]
    ):
        response = _patch(f"/rolloutGroup/{group_id}", body, key=f"k-bad-patch-{index}")
        assert response["statusCode"] == 400
        assert _body(response)["reason"] == "InvalidInput"
        assert _outbox(dsql) == []
        assert publisher.published == []

    assert dsql.tables["project_rollout_group"][0]["name"] == "North sites"


# --------------------------------------------------------------------------
# Own project manager (assignManager)
# --------------------------------------------------------------------------


def test_project_management__rollout_groups__assign_and_clear_own_manager(
    as_caller: Any, vp: GroupPolicyClient, dsql: Any, publisher: Any
) -> None:
    """Spec "A rollout group gets its own project manager" + the assign/clear
    command: 200, each change publishes exactly one state-change event."""
    project_id = _seed_project(dsql)
    group_id = _seed_group(dsql, project_id)
    _seed_project_manager(dsql, "pm-2", customer=ASSIGNED_CUSTOMER)
    as_caller(PM)

    assigned = _post(
        f"/rolloutGroup/{group_id}/assignManager",
        {"userId": "pm-2"},
        key="k-manager-1",
        correlation_id="corr-group-manager",
    )
    assert assigned["statusCode"] == 200
    assert _body(assigned)["ownProjectManagerUserId"] == "pm-2"
    assert dsql.tables["project_rollout_group"][0]["own_pm_user_id"] == "pm-2"

    assert len(_outbox(dsql)) == 1
    assert len(publisher.published) == 1
    envelope = publisher.published[0]
    assert envelope["type"] == GROUP_STATE_CHANGE_TYPE
    assert envelope["subject"] == group_id
    assert envelope["correlationid"] == "corr-group-manager"
    assert envelope["data"]["event"]["rolloutGroup"] == {
        "id": group_id,
        "ownProjectManagerUserId": "pm-2",
    }

    cleared = _post(
        f"/rolloutGroup/{group_id}/assignManager",
        {"userId": None},
        key="k-manager-2",
    )
    assert cleared["statusCode"] == 200
    assert _body(cleared)["ownProjectManagerUserId"] is None
    assert dsql.tables["project_rollout_group"][0]["own_pm_user_id"] is None

    assert len(_outbox(dsql)) == 2
    assert len(publisher.published) == 2
    clear_event = publisher.published[1]
    assert clear_event["type"] == GROUP_STATE_CHANGE_TYPE
    assert clear_event["data"]["event"]["rolloutGroup"] == {
        "id": group_id,
        "ownProjectManagerUserId": None,
    }


def test_project_management__rollout_groups__assign_manager_not_assigned_to_customer_rejected(
    as_caller: Any, vp: GroupPolicyClient, dsql: Any, publisher: Any
) -> None:
    """Spec "Assigning a manager not assigned to the customer is rejected":
    400 naming the reason, the group's own PM is unchanged, no event."""
    project_id = _seed_project(dsql)
    group_id = _seed_group(dsql, project_id, own_pm_user_id="pm-1")
    _seed_project_manager(dsql, "pm-3", customer=UNASSIGNED_CUSTOMER)
    as_caller(PM)

    response = _post(
        f"/rolloutGroup/{group_id}/assignManager",
        {"userId": "pm-3"},
        key="k-manager-other-customer",
    )
    assert response["statusCode"] == 400
    error = _body(response)
    assert error["reason"] == "InvalidInput"
    assert "pm-3" in error["message"]
    assert "not assigned" in error["message"]
    assert dsql.tables["project_rollout_group"][0]["own_pm_user_id"] == "pm-1"
    assert _outbox(dsql) == []
    assert publisher.published == []


def test_project_management__rollout_groups__assign_non_project_manager_rejected(
    as_caller: Any, vp: GroupPolicyClient, dsql: Any, publisher: Any
) -> None:
    """Spec "Assigning a non-project-manager is rejected": 400 naming the
    reason, the group is unchanged, no event."""
    project_id = _seed_project(dsql)
    group_id = _seed_group(dsql, project_id)
    _seed_project_manager(
        dsql, "user-nonpm", customer=ASSIGNED_CUSTOMER, has_role=False
    )
    as_caller(PM)

    response = _post(
        f"/rolloutGroup/{group_id}/assignManager",
        {"userId": "user-nonpm"},
        key="k-manager-nonpm",
    )
    assert response["statusCode"] == 400
    error = _body(response)
    assert error["reason"] == "InvalidInput"
    assert "user-nonpm" in error["message"]
    assert "project manager" in error["message"]
    assert dsql.tables["project_rollout_group"][0]["own_pm_user_id"] is None
    assert _outbox(dsql) == []
    assert publisher.published == []


# --------------------------------------------------------------------------
# Site membership (assignSite / removeSite)
# --------------------------------------------------------------------------


def test_project_management__rollout_groups__unreleased_site_assigned_then_removed(
    as_caller: Any, vp: GroupPolicyClient, dsql: Any, publisher: Any
) -> None:
    """Spec "An unreleased site is assigned to a group and removed again":
    assign 200 with the site listed; remove 200 with the site in no group;
    each change publishes exactly one state-change event."""
    project_id = _seed_project(dsql)
    group_id = _seed_group(dsql, project_id, name="North sites")
    site_a = _seed_site(dsql, project_id, "site-a")
    _seed_site(dsql, project_id, "site-b")
    as_caller(PM)

    assigned = _post(
        f"/rolloutGroup/{group_id}/assignSite",
        {"siteId": site_a},
        key="k-assign-site-1",
        correlation_id="corr-site-assign",
    )
    assert assigned["statusCode"] == 200
    body = _body(assigned)
    assert [site["id"] for site in body["memberSites"]] == [site_a]
    assert body["memberSites"][0]["siteCode"] == "site-a"
    assert body["memberSites"][0]["releaseState"] == "unreleased"
    assert dsql.tables["project_site"][0]["rollout_group_id"] == group_id
    # site-b stays in no group.
    assert dsql.tables["project_site"][1]["rollout_group_id"] is None

    assert len(_outbox(dsql)) == 1
    assert len(publisher.published) == 1
    envelope = publisher.published[0]
    assert envelope["type"] == GROUP_STATE_CHANGE_TYPE
    assert envelope["subject"] == group_id
    assert envelope["correlationid"] == "corr-site-assign"
    assert envelope["data"]["event"]["rolloutGroup"]["id"] == group_id
    assert [
        site["id"] for site in envelope["data"]["event"]["rolloutGroup"]["memberSites"]
    ] == [site_a]

    # The site membership change is audited on the projectSite entity.
    audit_rows = [
        row for row in _audit_rows(dsql) if row["entity_type"] == "projectSite"
    ]
    assert len(audit_rows) == 1
    assert audit_rows[0]["action"] == "update"
    assert audit_rows[0]["entity_id"] == site_a
    assert audit_rows[0]["old_values"] == {"rolloutGroupId": None}
    assert audit_rows[0]["new_values"] == {"rolloutGroupId": group_id}

    removed = _post(
        f"/rolloutGroup/{group_id}/removeSite",
        {"siteId": site_a},
        key="k-remove-site-1",
    )
    assert removed["statusCode"] == 200
    assert _body(removed)["memberSites"] == []
    assert dsql.tables["project_site"][0]["rollout_group_id"] is None

    assert len(_outbox(dsql)) == 2
    assert len(publisher.published) == 2
    second = publisher.published[1]
    assert second["type"] == GROUP_STATE_CHANGE_TYPE
    assert second["subject"] == group_id
    assert second["data"]["event"]["rolloutGroup"]["memberSites"] == []


def test_project_management__rollout_groups__reassign_site_to_another_group_rejected(
    as_caller: Any, vp: GroupPolicyClient, dsql: Any, publisher: Any
) -> None:
    """Spec "An unreleased site is assigned to a group and removed again":
    assigning a site already in another group is 400 naming the site; the
    group is unchanged and nothing publishes."""
    project_id = _seed_project(dsql)
    rg1 = _seed_group(dsql, project_id, name="North sites")
    rg2 = _seed_group(dsql, project_id, name="South sites")
    site_a = _seed_site(dsql, project_id, "site-a", rollout_group_id=rg1)
    as_caller(PM)

    response = _post(
        f"/rolloutGroup/{rg2}/assignSite",
        {"siteId": site_a},
        key="k-reassign-site",
    )
    assert response["statusCode"] == 400
    error = _body(response)
    assert error["reason"] == "InvalidInput"
    assert "site-a" in error["message"]
    assert rg1 in error["message"]
    assert dsql.tables["project_site"][0]["rollout_group_id"] == rg1
    assert _outbox(dsql) == []
    assert publisher.published == []


def test_project_management__rollout_groups__released_site_removal_rejected_409(
    as_caller: Any, vp: GroupPolicyClient, dsql: Any, publisher: Any
) -> None:
    """Spec "Removing a released site from its group is refused": 409 with a
    TMF Error body, reason SiteReleased, the group still lists the site and
    nothing publishes."""
    project_id = _seed_project(dsql)
    group_id = _seed_group(dsql, project_id, name="North sites")
    site_a = _seed_site(
        dsql,
        project_id,
        "site-a",
        release_state="released",
        rollout_group_id=group_id,
    )
    as_caller(PM)

    response = _post(
        f"/rolloutGroup/{group_id}/removeSite",
        {"siteId": site_a},
        key="k-remove-released",
    )
    assert response["statusCode"] == 409
    error = _body(response)
    assert error["reason"] == "SiteReleased"
    assert "site-a" in error["message"]
    assert "released" in error["message"]
    assert dsql.tables["project_site"][0]["rollout_group_id"] == group_id
    assert _outbox(dsql) == []
    assert publisher.published == []

    # The group still lists the site.
    fetched = _get(f"/rolloutGroup/{group_id}")
    assert [site["id"] for site in _body(fetched)["memberSites"]] == [site_a]


def test_project_management__rollout_groups__site_command_rejects_non_member_or_unknown(
    as_caller: Any, vp: GroupPolicyClient, dsql: Any, publisher: Any
) -> None:
    project_id = _seed_project(dsql)
    group_id = _seed_group(dsql, project_id)
    # site-b exists in the project but is in no group.
    site_b = _seed_site(dsql, project_id, "site-b")
    as_caller(PM)

    not_member = _post(
        f"/rolloutGroup/{group_id}/removeSite",
        {"siteId": site_b},
        key="k-remove-nonmember",
    )
    assert not_member["statusCode"] == 400
    assert _body(not_member)["reason"] == "InvalidInput"

    unknown = _post(
        f"/rolloutGroup/{group_id}/assignSite",
        {"siteId": str(uuid.uuid4())},
        key="k-assign-unknown-site",
    )
    assert unknown["statusCode"] == 404
    assert _body(unknown)["reason"] == "NotFound"

    assert _outbox(dsql) == []
    assert publisher.published == []


# --------------------------------------------------------------------------
# Idempotency, authorization and fail-closed policy
# --------------------------------------------------------------------------


def test_project_management__rollout_groups__duplicate_create_is_idempotent(
    as_caller: Any, vp: GroupPolicyClient, dsql: Any, publisher: Any
) -> None:
    """Spec "Duplicate group creation is idempotent": the same
    Idempotency-Key returns the original status and body, exactly one group
    exists and exactly one event is published."""
    project_id = _seed_project(dsql)
    as_caller(PM)
    body = {"customerProjectId": project_id, "name": "North sites"}

    first = _post("/rolloutGroup", body, key="k-dup-create")
    assert first["statusCode"] == 201
    second = _post("/rolloutGroup", body, key="k-dup-create")
    assert second["statusCode"] == 201
    assert second["body"] == first["body"]

    assert len(dsql.tables["project_rollout_group"]) == 1
    assert len(_outbox(dsql)) == 1
    assert len(publisher.published) == 1


def test_project_management__rollout_groups__unassigned_customer_rejected_403(
    as_caller: Any, vp: GroupPolicyClient, dsql: Any, publisher: Any
) -> None:
    """Spec "An unassigned customer is refused": 403 with a TMF Error body and
    no group created."""
    other_project = _seed_project(dsql, customer=UNASSIGNED_CUSTOMER, name="Other")
    as_caller(PM)

    response = _post(
        "/rolloutGroup",
        {"customerProjectId": other_project, "name": "North sites"},
        key="k-unassigned",
    )
    assert response["statusCode"] == 403
    assert _body(response)["reason"] == "Forbidden"
    assert dsql.tables.get("project_rollout_group", []) == []
    assert _outbox(dsql) == []
    assert publisher.published == []


def test_project_management__rollout_groups__no_token_rejected_401(
    monkeypatch: pytest.MonkeyPatch, dsql: Any, publisher: Any
) -> None:
    """Spec "An unassigned customer is refused" (second leg): a request
    without a valid access token is a 401 with a TMF Error body."""

    def fake_authenticate(event: Any, config: Any) -> None:
        raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="MissingToken")

    monkeypatch.setattr("galaxy_common.handler.authenticate", fake_authenticate)
    response = _post(
        "/rolloutGroup",
        {"customerProjectId": str(uuid.uuid4()), "name": "North sites"},
        key="k-no-token",
    )
    assert response["statusCode"] == 401
    error = _body(response)
    assert error["code"] == "401"
    assert error["reason"] == "MissingToken"
    assert _outbox(dsql) == []
    assert publisher.published == []


def test_project_management__rollout_groups__policy_outage_fails_closed_503(
    as_caller: Any, dsql: Any, publisher: Any
) -> None:
    """Spec "Policy-service outage fails closed": 503 TMF Error body and no
    group created."""
    project_id = _seed_project(dsql)
    deps.set_vp_client(GroupPolicyClient(raises=RuntimeError("VP down")))
    as_caller(PM)

    response = _post(
        "/rolloutGroup",
        {"customerProjectId": project_id, "name": "North sites"},
        key="k-policy-outage",
    )
    assert response["statusCode"] == 503
    error = _body(response)
    assert error["reason"] == "PolicyServiceUnavailable"
    assert dsql.tables.get("project_rollout_group", []) == []
    assert _outbox(dsql) == []
    assert publisher.published == []


def test_project_management__rollout_groups__missing_idempotency_key_rejected_400(
    as_caller: Any, vp: GroupPolicyClient, dsql: Any, publisher: Any
) -> None:
    """Every command requires ``Idempotency-Key`` (a missing key is 400 and
    writes nothing)."""
    project_id = _seed_project(dsql)
    as_caller(PM)
    response = _post(
        "/rolloutGroup",
        {"customerProjectId": project_id, "name": "North sites"},
        key=None,
    )
    assert response["statusCode"] == 400
    assert _body(response)["reason"] == "MissingIdempotencyKey"
    assert dsql.tables.get("project_rollout_group", []) == []
    assert _outbox(dsql) == []
    assert publisher.published == []


# --------------------------------------------------------------------------
# Router wiring (the seven rollout-group routes)
# --------------------------------------------------------------------------


def test_project_management__rollout_groups__list_reads_are_batched(
    as_caller: Any, vp: GroupPolicyClient, dsql: Any, publisher: Any
) -> None:
    """The rollout-group list batches its member-site reads: twelve groups
    with one member site each are listed in a constant number of DSQL queries
    (no per-group read)."""
    project_id = _seed_project(dsql)
    for index in range(12):
        group_id = _seed_group(dsql, project_id, name=f"Group {index}")
        _seed_site(
            dsql,
            project_id,
            f"site-{index:02d}",
            rollout_group_id=group_id,
        )
    as_caller(ADMIN)

    before = len(dsql.executed)
    response = _get("/rolloutGroup", query="limit=100")
    queries = dsql.executed[before:]

    assert response["statusCode"] == 200
    items = _body(response)
    assert len(items) == 12
    assert all(len(group["memberSites"]) == 1 for group in items)
    assert len(queries) <= 8, f"group list reads are not batched: {len(queries)}"


def test_project_management__rollout_groups__router_dispatches_every_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from project_management import hierarchy

    sentinel = {"statusCode": 418, "body": "{}", "headers": {}}
    called: list[tuple[str, str]] = []

    routes = [
        ("GET", f"{BASE_PATH}/rolloutGroup", "list_rollout_group_handler"),
        ("POST", f"{BASE_PATH}/rolloutGroup", "create_rollout_group_handler"),
        ("GET", f"{BASE_PATH}/rolloutGroup/{{id}}", "get_rollout_group_handler"),
        ("PATCH", f"{BASE_PATH}/rolloutGroup/{{id}}", "update_rollout_group_handler"),
        (
            "POST",
            f"{BASE_PATH}/rolloutGroup/{{id}}/assignManager",
            "assign_rollout_group_manager_handler",
        ),
        (
            "POST",
            f"{BASE_PATH}/rolloutGroup/{{id}}/assignSite",
            "assign_rollout_group_site_handler",
        ),
        (
            "POST",
            f"{BASE_PATH}/rolloutGroup/{{id}}/removeSite",
            "remove_rollout_group_site_handler",
        ),
    ]

    for method, path_template, attr in routes:

        def fake_handler(
            event: Any, context: Any, _method: str = method, _path: str = path_template
        ) -> dict[str, Any]:
            called.append((_method, _path))
            return sentinel

        monkeypatch.setattr(hierarchy, attr, fake_handler)

    for method, path_template, _attr in routes:
        path = path_template.replace("{id}", str(uuid.uuid4()))
        response = router.handler(make_api_event(method=method, path=path), None)
        assert response is sentinel

    assert len(called) == len(routes)
