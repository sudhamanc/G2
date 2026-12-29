"""Unit tests for the release domain and REST handlers (task 2.2,
add-project-hierarchy-model; design › Workflows › release command; Handlers
and modules; threat-model T3/R1).

Covers the project-management spec scenarios for releases:

- one rollout group has many releases (each created `pending`, 201 with the
  resource and a ``Location`` header; listable with paging headers);
- releasing a release moves every site ``unreleased → released`` atomically
  in one transaction — exactly one ``ReleaseStateChangeEvent`` plus one
  ``ProjectSiteStateChangeEvent`` per site, one ``stateChange`` audit entry
  per site, and no event for a site outside the release;
- an empty release is rejected 400;
- a site of another group (or a site in no group) is rejected 400;
- a site already in a release is rejected 400 (create and addSite);
- a release holding an already-released site is refused 409
  ``SiteAlreadyReleased`` atomically (release stays ``pending``, no site
  changes, no event);
- releasing an already-released release under a new key is 409
  ``ReleaseAlreadyReleased``;
- a duplicate release command under the same key is idempotent (sites
  transition once, no further event);
- a membership change on a released release is 409 (membership unchanged, no
  event); pending membership changes publish exactly one
  ``ReleaseStateChangeEvent``;
- an unauthorized caller is 403 and a request with no token 401; a policy
  outage fails closed 503;
- rejected commands publish nothing and write no release/audit rows.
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

#: The three release/site event types (contracts/asyncapi/project-management.yaml).
RELEASE_CREATE_TYPE = "galaxy.project-management.ReleaseCreateEvent"
RELEASE_STATE_CHANGE_TYPE = "galaxy.project-management.ReleaseStateChangeEvent"
SITE_STATE_CHANGE_TYPE = "galaxy.project-management.ProjectSiteStateChangeEvent"

#: The outbox/audit tables the PM component writes.
OUTBOX_TABLE = "project_outbox"
AUDIT_TABLE = "project_audit_record"

_NOW = datetime(2027, 1, 7, 9, 0, tzinfo=UTC)


class ReleasePolicyClient(FakePolicyClient):
    """The conftest ``FakePolicyClient`` plus the ``manageRelease`` semantics
    (customer-scoped: an assigned PM or admin; a Client or another role is an
    implicit deny)."""

    def _evaluate(
        self,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> str:
        if action.get("actionId") == "manageRelease":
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
def vp() -> ReleasePolicyClient:
    """Override the conftest policy fake with the release-aware one."""
    client = ReleasePolicyClient()
    deps.set_vp_client(client)
    return client


# --------------------------------------------------------------------------
# Helpers (seed data + HTTP calls through the delivered router)
# --------------------------------------------------------------------------


def _url(path: str) -> str:
    return f"{BASE_PATH}{path}"


def _post(
    path: str,
    body: Any = None,
    *,
    key: str | None = "k-1",
    correlation_id: str | None = None,
) -> dict[str, Any]:
    headers: dict[str, str] = {}
    if key is not None:
        headers["Idempotency-Key"] = key
    if correlation_id is not None:
        headers["X-Correlation-Id"] = correlation_id
    return router.handler(
        make_api_event(
            method="POST",
            path=_url(path),
            headers=headers,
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
    headers: dict[str, str] = {}
    if correlation_id is not None:
        headers["X-Correlation-Id"] = correlation_id
    return router.handler(
        make_api_event(
            method="GET",
            path=_url(path),
            headers=headers,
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
) -> str:
    group_id = str(uuid.uuid4())

    def work(conn: Any) -> None:
        conn.execute(
            "INSERT INTO project_rollout_group (id, customer_project_id, "
            "customer_external_id, name, own_pm_user_id, created_at, "
            "updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (group_id, project_id, customer, name, None, _NOW, _NOW),
        )

    db.transaction(work, provider=deps.get_provider())
    return group_id


def _seed_release(
    dsql: Any,
    *,
    group_id: str,
    project_id: str,
    site_ids: list[str],
    state: str = "pending",
    released_at: datetime | None = None,
) -> str:
    release_id = str(uuid.uuid4())

    def work(conn: Any) -> None:
        conn.execute(
            "INSERT INTO project_release (id, rollout_group_id, "
            "customer_project_id, state, released_at, created_at, updated_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (
                release_id,
                group_id,
                project_id,
                state,
                released_at,
                _NOW,
                _NOW,
            ),
        )
        for site_id in site_ids:
            conn.execute(
                "INSERT INTO project_release_site (release_id, site_id, "
                "created_at) VALUES (%s, %s, %s)",
                (release_id, site_id, _NOW),
            )

    db.transaction(work, provider=deps.get_provider())
    return release_id


def _site_row(dsql: Any, site_id: str) -> dict[str, Any]:
    for row in dsql.tables.get("project_site", []):
        if str(row["id"]) == site_id:
            return row
    raise AssertionError(f"site {site_id} not seeded")


@pytest.fixture
def world(dsql: Any) -> dict[str, Any]:
    """A project of the assigned customer (c-1), one rollout group and three
    unreleased member sites."""
    project_id = _seed_project(dsql)
    group_id = _seed_group(dsql, project_id)
    site_a = _seed_site(dsql, project_id, "site-a", rollout_group_id=group_id)
    site_b = _seed_site(dsql, project_id, "site-b", rollout_group_id=group_id)
    site_c = _seed_site(dsql, project_id, "site-c", rollout_group_id=group_id)
    return {
        "project": project_id,
        "group": group_id,
        "site_a": site_a,
        "site_b": site_b,
        "site_c": site_c,
    }


def _create_release(
    world: dict[str, Any],
    site_ids: list[str],
    *,
    key: str = "k-rel-1",
    correlation_id: str | None = None,
) -> dict[str, Any]:
    return _post(
        "/release",
        {"rolloutGroupId": world["group"], "siteIds": site_ids},
        key=key,
        correlation_id=correlation_id,
    )


# --------------------------------------------------------------------------
# Create / list / get
# --------------------------------------------------------------------------


def test_project_management__releases__one_group_has_many_releases(
    as_caller: Any, vp: ReleasePolicyClient, dsql: Any, publisher: Any, world: Any
) -> None:
    """Spec "One group has many releases": rel-1 holds site-a/site-b and rel-2
    site-c, both 201 in state pending, listable with paging headers."""
    as_caller(PM)
    first = _create_release(
        world,
        [world["site_a"], world["site_b"]],
        key="k-rel-1",
        correlation_id="corr-release-create-1",
    )
    assert first["statusCode"] == 201
    rel_1 = _body(first)
    rel_1_id = rel_1["id"]
    assert rel_1["@type"] == "Release"
    assert rel_1["href"] == f"{BASE_PATH}/release/{rel_1_id}"
    assert rel_1["rolloutGroupId"] == world["group"]
    assert rel_1["customerProjectId"] == world["project"]
    assert rel_1["state"] == "pending"
    assert rel_1["releasedDate"] is None
    assert [site["siteCode"] for site in rel_1["sites"]] == ["site-a", "site-b"]
    assert {site["releaseState"] for site in rel_1["sites"]} == {"unreleased"}
    lowered = {key.lower(): value for key, value in first["headers"].items()}
    assert lowered["location"] == f"{BASE_PATH}/release/{rel_1_id}"

    second = _create_release(world, [world["site_c"]], key="k-rel-2")
    assert second["statusCode"] == 201
    rel_2 = _body(second)
    rel_2_id = rel_2["id"]
    assert rel_2["state"] == "pending"
    assert [site["siteCode"] for site in rel_2["sites"]] == ["site-c"]

    # Both releases are listed for the group with the TMF630 paging headers.
    listed = _get("/release", query=f"rolloutGroupId={world['group']}")
    assert listed["statusCode"] == 200
    headers = {key.lower(): value for key, value in listed["headers"].items()}
    assert headers["x-total-count"] == "2"
    assert headers["x-result-count"] == "2"
    items = json.loads(listed["body"])
    assert {item["id"] for item in items} == {rel_1_id, rel_2_id}
    assert {item["state"] for item in items} == {"pending"}

    # Readable by id.
    fetched = _get(f"/release/{rel_1_id}")
    assert fetched["statusCode"] == 200
    assert _body(fetched)["id"] == rel_1_id
    assert [site["siteCode"] for site in _body(fetched)["sites"]] == [
        "site-a",
        "site-b",
    ]

    # Exactly one ReleaseCreateEvent per created release (full resource body).
    assert len(_outbox(dsql)) == 2
    assert len(publisher.published) == 2
    created_event = publisher.published[0]
    assert created_event["type"] == RELEASE_CREATE_TYPE
    assert created_event["subject"] == rel_1_id
    assert created_event["correlationid"] == "corr-release-create-1"
    assert "orderid" not in created_event
    assert created_event["id"] == created_event["data"]["eventId"]
    release_body = created_event["data"]["event"]["release"]
    assert release_body["id"] == rel_1_id
    assert release_body["state"] == "pending"
    assert release_body["rolloutGroupId"] == world["group"]
    assert [site["id"] for site in release_body["sites"]] == [
        world["site_a"],
        world["site_b"],
    ]
    assert publisher.published[1]["subject"] == rel_2_id


# --------------------------------------------------------------------------
# The atomic release command
# --------------------------------------------------------------------------


def test_project_management__releases__releasing_moves_sites_unreleased_to_released(
    as_caller: Any, vp: ReleasePolicyClient, dsql: Any, publisher: Any, world: Any
) -> None:
    """Spec "Releasing a release moves its sites unreleased to released":
    200 with state released; every site `released`; exactly one release event
    and one site event per member site (none for a site outside the release);
    one audit entry per site; all in the release transaction."""
    release_id = _seed_release(
        dsql,
        group_id=world["group"],
        project_id=world["project"],
        site_ids=[world["site_a"], world["site_b"]],
    )
    as_caller(PM)

    response = _post(
        f"/release/{release_id}/release",
        key="k-release-1",
        correlation_id="corr-release-1",
    )
    assert response["statusCode"] == 200
    body = _body(response)
    assert body["id"] == release_id
    assert body["state"] == "released"
    assert body["releasedDate"] is not None
    assert [site["siteCode"] for site in body["sites"]] == ["site-a", "site-b"]
    assert {site["releaseState"] for site in body["sites"]} == {"released"}

    # State transitioned in one transaction: both sites released, site-c kept
    # unreleased; the release row carries released_at.
    assert _site_row(dsql, world["site_a"])["release_state"] == "released"
    assert _site_row(dsql, world["site_b"])["release_state"] == "released"
    assert _site_row(dsql, world["site_c"])["release_state"] == "unreleased"
    release_row = dsql.tables["project_release"][0]
    assert release_row["state"] == "released"
    assert release_row["released_at"] is not None

    # Exactly one ReleaseStateChangeEvent (subject the release) and one
    # ProjectSiteStateChangeEvent per member site — nothing for site-c.
    assert len(_outbox(dsql)) == 3
    assert len(publisher.published) == 3
    release_events = [
        envelope
        for envelope in publisher.published
        if envelope["type"] == RELEASE_STATE_CHANGE_TYPE
    ]
    site_events = [
        envelope
        for envelope in publisher.published
        if envelope["type"] == SITE_STATE_CHANGE_TYPE
    ]
    assert len(release_events) == 1
    assert len(site_events) == 2
    release_event = release_events[0]
    assert release_event["subject"] == release_id
    assert release_event["correlationid"] == "corr-release-1"
    assert "orderid" not in release_event
    release_body = release_event["data"]["event"]["release"]
    assert release_body["id"] == release_id
    assert release_body["state"] == "released"
    assert [site["id"] for site in release_body["sites"]] == [
        world["site_a"],
        world["site_b"],
    ]
    assert {site["releaseState"] for site in release_body["sites"]} == {"released"}

    assert {event["subject"] for event in site_events} == {
        world["site_a"],
        world["site_b"],
    }
    assert world["site_c"] not in {event["subject"] for event in site_events}
    for event in site_events:
        assert event["correlationid"] == "corr-release-1"
        assert "orderid" not in event
        project_site = event["data"]["event"]["projectSite"]
        assert project_site["releaseState"] == "released"
        assert project_site["previousReleaseState"] == "unreleased"
        assert project_site["id"] == event["subject"]

    # One stateChange audit entry per site, with old/new release state and the
    # correlation id.
    audit_rows = _audit_rows(dsql)
    assert len(audit_rows) == 2
    assert {row["entity_id"] for row in audit_rows} == {
        world["site_a"],
        world["site_b"],
    }
    for row in audit_rows:
        assert row["entity_type"] == "projectSite"
        assert row["action"] == "stateChange"
        assert row["old_values"] == {"releaseState": "unreleased"}
        assert row["new_values"] == {"releaseState": "released"}
        assert row["correlation_id"] == "corr-release-1"
        assert row["actor_type"] == "human"
        assert row["actor_id"] == PM.subject


def test_project_management__releases__empty_release_rejected_400(
    as_caller: Any, vp: ReleasePolicyClient, dsql: Any, publisher: Any, world: Any
) -> None:
    """Spec "An empty release is rejected": 400 with a TMF Error body and no
    release is stored (empty, missing siteIds or a non-closed key)."""
    as_caller(PM)
    bodies = [
        {"rolloutGroupId": world["group"], "siteIds": []},
        {"rolloutGroupId": world["group"]},
        {
            "rolloutGroupId": world["group"],
            "siteIds": [world["site_a"]],
            "state": "released",
        },
    ]
    for index, body in enumerate(bodies):
        response = _post("/release", body, key=f"k-empty-{index}")
        assert response["statusCode"] == 400
        assert _body(response)["reason"] == "InvalidInput"

    assert dsql.tables.get("project_release", []) == []
    assert _outbox(dsql) == []
    assert publisher.published == []


def test_project_management__releases__site_of_another_group_rejected_400(
    as_caller: Any, vp: ReleasePolicyClient, dsql: Any, publisher: Any, world: Any
) -> None:
    """Spec "A site of another group is rejected": 400 naming the site, no
    release stored, nothing published."""
    other_group = _seed_group(dsql, world["project"], name="South sites")
    other_site = _seed_site(
        dsql, world["project"], "site-x", rollout_group_id=other_group
    )
    loose_site = _seed_site(dsql, world["project"], "site-loose")
    as_caller(PM)

    response = _create_release(world, [other_site], key="k-other-group")
    assert response["statusCode"] == 400
    error = _body(response)
    assert error["reason"] == "InvalidInput"
    assert "site-x" in error["message"]

    # A whole create with one valid and one ungrouped site is rejected (no
    # partial release is stored).
    response = _create_release(world, [world["site_a"], loose_site], key="k-loose-site")
    assert response["statusCode"] == 400
    assert "site-loose" in _body(response)["message"]

    assert dsql.tables.get("project_release", []) == []
    assert dsql.tables.get("project_release_site", []) == []
    assert _outbox(dsql) == []
    assert publisher.published == []


def test_project_management__releases__site_already_in_release_rejected_400(
    as_caller: Any, vp: ReleasePolicyClient, dsql: Any, publisher: Any, world: Any
) -> None:
    """Spec "A site already in a release is rejected": a site in rel-1 is
    rejected 400 when named in a new release or in addSite of rel-2; neither
    release nor site changes and nothing publishes."""
    rel_1 = _seed_release(
        dsql,
        group_id=world["group"],
        project_id=world["project"],
        site_ids=[world["site_a"]],
    )
    rel_2 = _seed_release(
        dsql,
        group_id=world["group"],
        project_id=world["project"],
        site_ids=[world["site_b"]],
    )
    as_caller(PM)

    # Creating a new release naming site-a (already in rel-1) is refused.
    created = _create_release(
        world, [world["site_c"], world["site_a"]], key="k-site-taken-create"
    )
    assert created["statusCode"] == 400
    error = _body(created)
    assert error["reason"] == "InvalidInput"
    assert "site-a" in error["message"]
    assert rel_1 in error["message"]
    assert sorted(str(row["id"]) for row in dsql.tables["project_release"]) == sorted(
        [rel_1, rel_2]
    )

    # Adding site-a (in rel-1) to rel-2 is refused too.
    added = _post(
        f"/release/{rel_2}/addSite",
        {"siteId": world["site_a"]},
        key="k-site-taken-add",
    )
    assert added["statusCode"] == 400
    error = _body(added)
    assert error["reason"] == "InvalidInput"
    assert "site-a" in error["message"]
    assert rel_1 in error["message"]

    # Membership unchanged: rel-1 still holds site-a and rel-2 still site-b.
    members = {
        (str(row["release_id"]), str(row["site_id"]))
        for row in dsql.tables["project_release_site"]
    }
    assert members == {(rel_1, world["site_a"]), (rel_2, world["site_b"])}
    assert _outbox(dsql) == []
    assert publisher.published == []


def test_project_management__releases__released_site_in_batch_refuses_whole_release(
    as_caller: Any, vp: ReleasePolicyClient, dsql: Any, publisher: Any, world: Any
) -> None:
    """Spec "A release holding an already-released site is refused atomically":
    409 naming the site and its state; site-a stays unreleased, the release
    stays pending, no event and no audit entry."""
    project_id = _seed_project(dsql)
    group_id = _seed_group(dsql, project_id)
    site_unreleased = _seed_site(dsql, project_id, "site-a", rollout_group_id=group_id)
    site_released = _seed_site(
        dsql,
        project_id,
        "site-b",
        rollout_group_id=group_id,
        release_state="released",
    )
    release_id = _seed_release(
        dsql,
        group_id=group_id,
        project_id=project_id,
        site_ids=[site_unreleased, site_released],
    )
    as_caller(PM)

    response = _post(
        f"/release/{release_id}/release",
        key="k-batch-released-site",
        correlation_id="corr-batch-refused",
    )
    assert response["statusCode"] == 409
    error = _body(response)
    assert error["reason"] == "SiteAlreadyReleased"
    assert "site-b" in error["message"]
    assert "released" in error["message"]

    # Nothing changed: the release stays pending, site-a unreleased, site-b
    # released; no event, no outbox row, no audit entry.
    assert dsql.tables["project_release"][0]["state"] == "pending"
    assert dsql.tables["project_release"][0]["released_at"] is None
    assert _site_row(dsql, site_unreleased)["release_state"] == "unreleased"
    assert _site_row(dsql, site_released)["release_state"] == "released"
    assert _outbox(dsql) == []
    assert publisher.published == []
    assert _audit_rows(dsql) == []


def test_project_management__releases__already_released_release_is_409_under_new_key(
    as_caller: Any, vp: ReleasePolicyClient, dsql: Any, publisher: Any, world: Any
) -> None:
    """Spec "Releasing an already-released release is refused": 409
    ReleaseAlreadyReleased under a new key, no state change, no event."""
    released_at = datetime(2027, 1, 8, 8, 0, tzinfo=UTC)
    release_id = _seed_release(
        dsql,
        group_id=world["group"],
        project_id=world["project"],
        site_ids=[world["site_a"]],
        state="released",
        released_at=released_at,
    )
    as_caller(PM)

    response = _post(
        f"/release/{release_id}/release",
        key="k-new-key-on-released",
    )
    assert response["statusCode"] == 409
    error = _body(response)
    assert error["reason"] == "ReleaseAlreadyReleased"
    assert release_id in error["message"]

    assert dsql.tables["project_release"][0]["state"] == "released"
    assert dsql.tables["project_release"][0]["released_at"] == released_at
    assert _outbox(dsql) == []
    assert publisher.published == []
    assert _audit_rows(dsql) == []


def test_project_management__releases__duplicate_release_command_is_idempotent(
    as_caller: Any, vp: ReleasePolicyClient, dsql: Any, publisher: Any, world: Any
) -> None:
    """Spec "Duplicate release command is idempotent": the same key returns
    the original status and body and the sites transition once (one release
    event + one site event per site, one audit entry per site)."""
    release_id = _seed_release(
        dsql,
        group_id=world["group"],
        project_id=world["project"],
        site_ids=[world["site_a"], world["site_b"]],
    )
    as_caller(PM)

    first = _post(
        f"/release/{release_id}/release",
        key="k-release-dup",
        correlation_id="corr-release-dup",
    )
    assert first["statusCode"] == 200
    second = _post(
        f"/release/{release_id}/release",
        key="k-release-dup",
        correlation_id="corr-release-dup",
    )
    assert second["statusCode"] == 200
    assert second["body"] == first["body"]

    # The transition happened exactly once: 3 outbox rows, 3 published events,
    # 2 audit rows (no duplicates).
    assert len(_outbox(dsql)) == 3
    assert len(publisher.published) == 3
    assert len(_audit_rows(dsql)) == 2
    assert _site_row(dsql, world["site_a"])["release_state"] == "released"
    assert _site_row(dsql, world["site_b"])["release_state"] == "released"


def test_project_management__releases__membership_change_on_released_release_is_409(
    as_caller: Any, vp: ReleasePolicyClient, dsql: Any, publisher: Any, world: Any
) -> None:
    """Spec "Membership change on a released release is refused": addSite and
    removeSite are 409, the membership is unchanged and nothing publishes."""
    # A released release holding one released site (site-a), site-b in group.
    released_at = datetime(2027, 1, 8, 8, 0, tzinfo=UTC)
    site_a = _site_row(dsql, world["site_a"])
    site_a["release_state"] = "released"
    release_id = _seed_release(
        dsql,
        group_id=world["group"],
        project_id=world["project"],
        site_ids=[world["site_a"]],
        state="released",
        released_at=released_at,
    )
    as_caller(PM)

    add = _post(
        f"/release/{release_id}/addSite",
        {"siteId": world["site_b"]},
        key="k-add-to-released",
    )
    assert add["statusCode"] == 409
    assert _body(add)["reason"] == "StateConflict"

    remove = _post(
        f"/release/{release_id}/removeSite",
        {"siteId": world["site_a"]},
        key="k-remove-from-released",
    )
    assert remove["statusCode"] == 409
    assert _body(remove)["reason"] == "StateConflict"

    members = [
        str(row["site_id"])
        for row in dsql.tables["project_release_site"]
        if str(row["release_id"]) == release_id
    ]
    assert members == [world["site_a"]]
    assert _outbox(dsql) == []
    assert publisher.published == []

    fetched = _get(f"/release/{release_id}")
    assert [site["id"] for site in _body(fetched)["sites"]] == [world["site_a"]]


# --------------------------------------------------------------------------
# Pending-release membership changes
# --------------------------------------------------------------------------


def test_project_management__releases__pending_membership_change_publishes_one_event(
    as_caller: Any, vp: ReleasePolicyClient, dsql: Any, publisher: Any, world: Any
) -> None:
    """Spec "Changing a pending release's membership publishes one state-change
    event": addSite then removeSite each publish exactly one
    ReleaseStateChangeEvent with the new membership."""
    release_id = _seed_release(
        dsql,
        group_id=world["group"],
        project_id=world["project"],
        site_ids=[world["site_a"]],
    )
    as_caller(PM)

    added = _post(
        f"/release/{release_id}/addSite",
        {"siteId": world["site_b"]},
        key="k-add-site-b",
        correlation_id="corr-add-site-b",
    )
    assert added["statusCode"] == 200
    body = _body(added)
    assert body["state"] == "pending"
    assert [site["siteCode"] for site in body["sites"]] == ["site-a", "site-b"]

    assert len(_outbox(dsql)) == 1
    assert len(publisher.published) == 1
    first_event = publisher.published[0]
    assert first_event["type"] == RELEASE_STATE_CHANGE_TYPE
    assert first_event["subject"] == release_id
    assert first_event["correlationid"] == "corr-add-site-b"
    assert "orderid" not in first_event
    release_body = first_event["data"]["event"]["release"]
    assert release_body["id"] == release_id
    assert release_body["state"] == "pending"
    assert [site["id"] for site in release_body["sites"]] == [
        world["site_a"],
        world["site_b"],
    ]

    removed = _post(
        f"/release/{release_id}/removeSite",
        {"siteId": world["site_a"]},
        key="k-remove-site-a",
        correlation_id="corr-remove-site-a",
    )
    assert removed["statusCode"] == 200
    body = _body(removed)
    assert [site["siteCode"] for site in body["sites"]] == ["site-b"]

    assert len(_outbox(dsql)) == 2
    assert len(publisher.published) == 2
    second_event = publisher.published[1]
    assert second_event["type"] == RELEASE_STATE_CHANGE_TYPE
    assert second_event["subject"] == release_id
    assert [
        site["id"] for site in second_event["data"]["event"]["release"]["sites"]
    ] == [world["site_b"]]
    members = [
        str(row["site_id"])
        for row in dsql.tables["project_release_site"]
        if str(row["release_id"]) == release_id
    ]
    assert members == [world["site_b"]]


def test_project_management__releases__add_site_already_in_same_release_is_noop(
    as_caller: Any, vp: ReleasePolicyClient, dsql: Any, publisher: Any, world: Any
) -> None:
    """Adding a site already in this release is an idempotent no-op (200, the
    membership is unchanged and no event is published)."""
    release_id = _seed_release(
        dsql,
        group_id=world["group"],
        project_id=world["project"],
        site_ids=[world["site_a"]],
    )
    as_caller(PM)

    response = _post(
        f"/release/{release_id}/addSite",
        {"siteId": world["site_a"]},
        key="k-add-same-site",
    )
    assert response["statusCode"] == 200
    assert [site["id"] for site in _body(response)["sites"]] == [world["site_a"]]
    assert _outbox(dsql) == []
    assert publisher.published == []


def test_project_management__releases__removing_last_site_rejected_400(
    as_caller: Any, vp: ReleasePolicyClient, dsql: Any, publisher: Any, world: Any
) -> None:
    """A release holds one or more sites: removing its only site is a 400 and
    the membership is unchanged."""
    release_id = _seed_release(
        dsql,
        group_id=world["group"],
        project_id=world["project"],
        site_ids=[world["site_a"]],
    )
    as_caller(PM)

    response = _post(
        f"/release/{release_id}/removeSite",
        {"siteId": world["site_a"]},
        key="k-remove-last-site",
    )
    assert response["statusCode"] == 400
    assert _body(response)["reason"] == "InvalidInput"
    assert [str(row["site_id"]) for row in dsql.tables["project_release_site"]] == [
        world["site_a"]
    ]
    assert _outbox(dsql) == []
    assert publisher.published == []


def test_project_management__releases__release_site_command_is_closed(
    as_caller: Any, vp: ReleasePolicyClient, dsql: Any, publisher: Any, world: Any
) -> None:
    """The addSite/removeSite payload is closed against ``{siteId}``: an extra
    key or a missing siteId is a 400 and the membership is unchanged."""
    release_id = _seed_release(
        dsql,
        group_id=world["group"],
        project_id=world["project"],
        site_ids=[world["site_a"]],
    )
    as_caller(PM)

    for index, body in enumerate(
        [
            {"siteId": world["site_b"], "releaseId": release_id},
            {},
            {"siteId": ""},
        ]
    ):
        response = _post(
            f"/release/{release_id}/addSite", body, key=f"k-bad-site-cmd-{index}"
        )
        assert response["statusCode"] == 400
        assert _body(response)["reason"] == "InvalidInput"

    members = [
        str(row["site_id"])
        for row in dsql.tables["project_release_site"]
        if str(row["release_id"]) == release_id
    ]
    assert members == [world["site_a"]]
    assert _outbox(dsql) == []
    assert publisher.published == []


# --------------------------------------------------------------------------
# Authorization / authentication / fail-closed policy
# --------------------------------------------------------------------------


def test_project_management__releases__unauthorized_customer_is_403(
    as_caller: Any, vp: ReleasePolicyClient, dsql: Any, publisher: Any
) -> None:
    """Spec "An unauthorized release command is refused": a caller not
    authorized to manage the project's customer is a 403 with no state change
    and no event."""
    other_project = _seed_project(
        dsql, customer=UNASSIGNED_CUSTOMER, name="Other customer project"
    )
    other_group = _seed_group(
        dsql, other_project, customer=UNASSIGNED_CUSTOMER, name="Other group"
    )
    other_site = _seed_site(dsql, other_project, "site-x", rollout_group_id=other_group)
    other_release = _seed_release(
        dsql,
        group_id=other_group,
        project_id=other_project,
        site_ids=[other_site],
    )
    as_caller(PM)  # assigned to c-1 only

    create = _post(
        "/release",
        {"rolloutGroupId": other_group, "siteIds": [other_site]},
        key="k-unauthorized-create",
    )
    assert create["statusCode"] == 403
    assert _body(create)["reason"] == "Forbidden"

    release = _post(f"/release/{other_release}/release", key="k-unauthorized-release")
    assert release["statusCode"] == 403
    assert _body(release)["reason"] == "Forbidden"

    assert dsql.tables["project_release"][0]["state"] == "pending"
    assert _site_row(dsql, other_site)["release_state"] == "unreleased"
    assert _outbox(dsql) == []
    assert publisher.published == []


def test_project_management__releases__no_token_rejected_401(
    monkeypatch: pytest.MonkeyPatch, dsql: Any, publisher: Any, world: Any
) -> None:
    """Spec "An unauthorized release command is refused" (second leg): a
    request without a valid access token is a 401 with a TMF Error body."""

    def fake_authenticate(event: Any, config: Any) -> None:
        raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="MissingToken")

    monkeypatch.setattr("galaxy_common.handler.authenticate", fake_authenticate)
    response = _create_release(world, [world["site_a"]], key="k-no-token")
    assert response["statusCode"] == 401
    error = _body(response)
    assert error["code"] == "401"
    assert error["reason"] == "MissingToken"
    assert dsql.tables.get("project_release", []) == []
    assert _outbox(dsql) == []
    assert publisher.published == []


def test_project_management__releases__policy_outage_fails_closed_503(
    as_caller: Any, dsql: Any, publisher: Any, world: Any
) -> None:
    """A Cedar outage on a release command fails closed with 503
    PolicyServiceUnavailable and creates no release."""
    deps.set_vp_client(ReleasePolicyClient(raises=RuntimeError("VP down")))
    as_caller(PM)
    response = _create_release(world, [world["site_a"]], key="k-policy-outage")
    assert response["statusCode"] == 503
    assert _body(response)["reason"] == "PolicyServiceUnavailable"
    assert dsql.tables.get("project_release", []) == []
    assert _outbox(dsql) == []
    assert publisher.published == []


def test_project_management__releases__missing_idempotency_key_rejected_400(
    as_caller: Any, vp: ReleasePolicyClient, dsql: Any, publisher: Any, world: Any
) -> None:
    """Every release command requires ``Idempotency-Key``: a missing key is a
    400 and writes nothing."""
    as_caller(PM)
    response = _create_release(world, [world["site_a"]], key=None)
    assert response["statusCode"] == 400
    assert _body(response)["reason"] == "MissingIdempotencyKey"
    assert dsql.tables.get("project_release", []) == []
    assert _outbox(dsql) == []
    assert publisher.published == []


# --------------------------------------------------------------------------
# 404s and router wiring
# --------------------------------------------------------------------------


def test_project_management__releases__unknown_release_is_404(
    as_caller: Any, vp: ReleasePolicyClient, dsql: Any, publisher: Any, world: Any
) -> None:
    as_caller(PM)
    missing = str(uuid.uuid4())

    fetched = _get(f"/release/{missing}")
    assert fetched["statusCode"] == 404
    assert _body(fetched)["reason"] == "NotFound"
    assert missing in _body(fetched)["message"]

    released = _post(f"/release/{missing}/release", key="k-unknown-release")
    assert released["statusCode"] == 404
    assert _body(released)["reason"] == "NotFound"

    added = _post(
        f"/release/{missing}/addSite",
        {"siteId": world["site_a"]},
        key="k-unknown-release-add",
    )
    assert added["statusCode"] == 404

    assert _outbox(dsql) == []
    assert publisher.published == []


def test_project_management__releases__router_dispatches_every_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from project_management import hierarchy

    sentinel = {"statusCode": 418, "body": "{}", "headers": {}}
    called: list[tuple[str, str]] = []

    routes = [
        ("GET", f"{BASE_PATH}/release", "list_release_handler"),
        ("POST", f"{BASE_PATH}/release", "create_release_handler"),
        ("GET", f"{BASE_PATH}/release/{{id}}", "get_release_handler"),
        (
            "POST",
            f"{BASE_PATH}/release/{{id}}/addSite",
            "add_release_site_handler",
        ),
        (
            "POST",
            f"{BASE_PATH}/release/{{id}}/removeSite",
            "remove_release_site_handler",
        ),
        (
            "POST",
            f"{BASE_PATH}/release/{{id}}/release",
            "release_release_handler",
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


# --------------------------------------------------------------------------
# Bounded DSQL reads — no N+1 per site or per release (F-06)
# --------------------------------------------------------------------------


def test_project_management__releases__list_reads_are_batched(
    as_caller: Any, vp: ReleasePolicyClient, dsql: Any, publisher: Any
) -> None:
    """A page of five releases (three sites each) reads its member sites in a
    constant number of DSQL queries (no per-release or per-site reads)."""
    project_id = _seed_project(dsql)
    group_id = _seed_group(dsql, project_id)
    site_ids = [
        _seed_site(dsql, project_id, f"site-{index:02d}", rollout_group_id=group_id)
        for index in range(15)
    ]
    for release_index in range(5):
        _seed_release(
            dsql,
            group_id=group_id,
            project_id=project_id,
            site_ids=site_ids[release_index * 3 : (release_index + 1) * 3],
            state="pending",
        )
    as_caller(ADMIN)

    before = len(dsql.executed)
    response = _get("/release")
    queries = dsql.executed[before:]

    assert response["statusCode"] == 200
    items = _body(response)
    assert len(items) == 5
    assert all(len(item["sites"]) == 3 for item in items)
    assert len(queries) <= 8, f"release list reads are not batched: {len(queries)}"


def test_project_management__releases__release_command_site_reads_are_batched(
    as_caller: Any, vp: ReleasePolicyClient, dsql: Any, publisher: Any
) -> None:
    """The atomic release command reads its member sites in batch: the
    ``project_site`` SELECT count stays constant for six sites (the prior
    per-site loop issued one SELECT per site per read)."""
    project_id = _seed_project(dsql)
    group_id = _seed_group(dsql, project_id)
    site_ids = [
        _seed_site(dsql, project_id, f"site-{index:02d}", rollout_group_id=group_id)
        for index in range(6)
    ]
    release_id = _seed_release(
        dsql,
        group_id=group_id,
        project_id=project_id,
        site_ids=site_ids,
        state="pending",
    )
    as_caller(PM)

    before = len(dsql.executed)
    response = _post(f"/release/{release_id}/release", key="k-release-batch")
    queries = dsql.executed[before:]

    assert response["statusCode"] == 200
    site_selects = [sql for sql, _ in queries if "FROM project_site" in sql]
    assert len(site_selects) <= 3, (
        f"release command site reads are not batched: {len(site_selects)}"
    )
    assert {site["releaseState"] for site in _body(response)["sites"]} == {"released"}
