"""Unit tests for the ``userGroupMember`` handler (add-user-groups task 3.3).

Covers the group-admin membership surface (design › Decision 1, Decision 4,
Decision 10, Handlers steps 7–8; ADR-0051):

- a group admin adds an existing active user to a group they administer
  (201 + ``Location`` + ``UserGroupMember`` body) and the membership appears on
  read-back and in the member's next-request effective coverage;
- a group admin removes a member (204) and the coverage is revoked;
- an admin can add/remove a member of any group, audited with the request's
  correlation id;
- an unknown or disabled user is 400 with no row and no audit row;
- an existing member added with a new ``Idempotency-Key`` is 409;
- a same-key replay returns the original status/body with the current
  correlation id, one membership and one audit row;
- removing a non-member is 404 for an admin and 403 for a non-admin, with the
  identical 403 body for an unknown id and another group's membership (no
  existence oracle, no data);
- a group admin targeting a group they do not administer or an unknown group
  is denied 403 by Cedar before any group/user load, with a ``request.denied``
  audit row;
- a caller with neither authority and an M2M Client token are denied 403;
- a policy-service outage fails closed 503 ``PolicyServiceUnavailable`` with a
  ``request.unavailable`` audit row and no change;
- invalid payloads are 400 (admin) and, when the body carries no group id,
  403 before parse for a non-admin; a failed command writes nothing and does
  not consume its key;
- the OCC conflict retry re-runs the write transaction once, and the 23505
  unique backstop maps to 409.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from galaxy_common.auth import use_caller
from galaxy_common.directory import customer_scope
from galaxy_common.handler import TmfRequest, parse_request
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from identity_access_fakedb import FakeDSQL
from identity_access_principals import (
    ADMIN,
    GROUP_ADMIN,
    M2M,
    USER,
    GroupPolicyClient,
)

from identity_access import deps
from identity_access.group_members import (
    create_user_group_member,
    delete_user_group_member,
    handler,
)

BASE = "/tmf-api/identityAccessManagement/v1"
MEMBER_PATH = f"{BASE}/userGroupMember"


class FakeLambdaContext:
    function_name = "identity-access-group-members-test"

    def get_remaining_time_in_millis(self) -> int:
        return 300000


def _request(
    method: str,
    path: str,
    *,
    body: Any = None,
    headers: dict[str, str] | None = None,
) -> TmfRequest:
    return parse_request(
        make_api_event(method=method, path=path, body=body, headers=headers or {})
    )


def _member_event(
    group_id: Any,
    user_id: str,
    *,
    key: str | None = "key-member-1",
    correlation: str | None = None,
) -> dict[str, Any]:
    headers: dict[str, str] = {}
    if key is not None:
        headers["Idempotency-Key"] = key
    if correlation is not None:
        headers["X-Correlation-Id"] = correlation
    return make_api_event(
        method="POST",
        path=MEMBER_PATH,
        body={"group": {"id": str(group_id)}, "user": {"id": user_id}},
        headers=headers,
    )


def _delete_event(
    member_id: Any,
    *,
    key: str = "key-member-delete",
    correlation: str | None = None,
) -> dict[str, Any]:
    headers: dict[str, str] = {"Idempotency-Key": key}
    if correlation is not None:
        headers["X-Correlation-Id"] = correlation
    return make_api_event(
        method="DELETE",
        path=f"{MEMBER_PATH}/{member_id}",
        headers=headers,
    )


@pytest.fixture
def group_policy() -> GroupPolicyClient:
    """The Cedar-like group policy fake (allows admin / own-group admin)."""
    client = GroupPolicyClient()
    deps.set_vp_client(client)
    return client


def _seed_active_user(dsql: FakeDSQL, user_id: str, *, status: str = "active") -> None:
    dsql.seed(
        "identity_user",
        [
            {
                "id": uuid.uuid4(),
                "user_id": user_id,
                "email": f"{user_id}@example.internal",
                "status": status,
            }
        ],
    )


def _seed_group(
    dsql: FakeDSQL,
    name: str = "Connectivity PMs",
    *,
    admins: tuple[str, ...] = (GROUP_ADMIN.subject,),
    covered_customers: tuple[str, ...] = ("customer-b",),
) -> uuid.UUID:
    return dsql.seed_user_group(
        name, admins=admins, covered_customers=covered_customers
    )


def _member_rows(dsql: FakeDSQL) -> list[dict[str, Any]]:
    return list(dsql.tables.get("identity_user_group_member", []))


def _audit_rows(dsql: FakeDSQL) -> list[dict[str, Any]]:
    return list(dsql.tables.get("identity_audit_entry", []))


# ---------------------------------------------------------------------------
# Group admin adds / removes members of their own group
# ---------------------------------------------------------------------------


def test_group_admin_adds_existing_user_201_location_and_read_back(
    dsql: FakeDSQL, group_policy: GroupPolicyClient
) -> None:
    """Group admin adds an existing active user: 201 + Location + TMF body,
    the membership row is stored, and the member covers the group's customer
    on the next request."""
    _seed_active_user(dsql, "pm-2")
    group_id = _seed_group(dsql)
    with use_caller(GROUP_ADMIN):
        resp = create_user_group_member(
            _request(
                "POST",
                MEMBER_PATH,
                body={"group": {"id": str(group_id)}, "user": {"id": "pm-2"}},
            )
        )
    assert resp.status == 201
    body = resp.body
    assert body["@type"] == "UserGroupMember"
    assert body["group"] == {
        "id": str(group_id),
        "href": f"{BASE}/userGroup/{group_id}",
        "@type": "UserGroup",
    }
    assert body["user"] == {
        "id": "pm-2",
        "href": f"{BASE}/user/pm-2",
        "@type": "User",
    }
    assert body["displayName"] == "pm-2@example.internal"
    assert body["addedAt"]
    assert body["href"] == f"{BASE}/userGroupMember/{body['id']}"
    assert resp.headers["Location"] == body["href"]

    # Read-back: one membership row for the group with the returned id.
    rows = _member_rows(dsql)
    assert len(rows) == 1
    assert str(rows[0]["id"]) == body["id"]
    assert str(rows[0]["group_id"]) == str(group_id)
    assert rows[0]["user_id"] == "pm-2"

    # Next-request coverage: the member now covers the group's customer.
    assigned, _ = customer_scope(
        "pm-2", ("customerProjectManager",), provider=deps.get_provider()
    )
    assert assigned == ["customer-b"]

    # Audit row in the same transaction: target group id, verified actor.
    audits = _audit_rows(dsql)
    assert len(audits) == 1
    assert audits[0]["action"] == "userGroup.member.add"
    assert audits[0]["target"] == str(group_id)
    assert audits[0]["outcome"] == "success"
    assert audits[0]["actor"] == GROUP_ADMIN.subject
    assert audits[0]["correlation_id"]

    # One Cedar decision naming the target group.
    calls = group_policy.calls
    assert len(calls) == 1
    assert calls[0]["action"]["actionId"] == "manageGroupMembership"
    assert calls[0]["resource"]["entityType"] == "UserGroupMember"
    assert calls[0]["context"]["targetGroup"] == {"string": str(group_id)}


def test_group_admin_removes_member_204_and_coverage_revoked(
    dsql: FakeDSQL, group_policy: GroupPolicyClient
) -> None:
    """Group admin removes a member: 204 with no body, the membership row is
    gone and the member loses the group's covered customer."""
    _seed_active_user(dsql, "pm-2")
    group_id = _seed_group(dsql)
    member_id = dsql.seed_user_group_member(group_id, "pm-2")
    with use_caller(GROUP_ADMIN):
        resp = delete_user_group_member(
            _request("DELETE", f"{MEMBER_PATH}/{member_id}")
        )
    assert resp.status == 204
    assert resp.body is None
    assert _member_rows(dsql) == []

    assigned, _ = customer_scope(
        "pm-2", ("customerProjectManager",), provider=deps.get_provider()
    )
    assert assigned == []

    audits = _audit_rows(dsql)
    assert len(audits) == 1
    assert audits[0]["action"] == "userGroup.member.remove"
    assert audits[0]["target"] == str(group_id)
    assert audits[0]["outcome"] == "success"
    assert audits[0]["actor"] == GROUP_ADMIN.subject


def test_admin_adds_and_removes_member_of_any_group_with_audit_correlation(
    moto_table: str,
    dsql: FakeDSQL,
    group_policy: GroupPolicyClient,
    as_caller: Any,
) -> None:
    """A platform admin adds and removes a member of a group they do not
    administer: 201 + location, 204, with both audit rows carrying the group
    target, actor, outcome and the request's correlation id."""
    _seed_active_user(dsql, "pm-2")
    group_id = dsql.seed_user_group(
        "Connectivity PMs", admins=["other-sub"], covered_customers=["customer-b"]
    )
    as_caller(ADMIN)

    added = handler(
        _member_event(
            group_id,
            "pm-2",
            key="key-admin-add",
            correlation="corr-admin-add",
        ),
        FakeLambdaContext(),
    )
    assert added["statusCode"] == 201
    body = json.loads(added["body"])
    assert added["headers"]["location"] == body["href"]
    assert body["displayName"] == "pm-2@example.internal"
    assert len(_member_rows(dsql)) == 1

    removed = handler(
        _delete_event(
            body["id"], key="key-admin-remove", correlation="corr-admin-remove"
        ),
        FakeLambdaContext(),
    )
    assert removed["statusCode"] == 204
    assert removed["body"] == ""
    assert _member_rows(dsql) == []

    audits = {row["action"]: row for row in _audit_rows(dsql)}
    assert set(audits) == {"userGroup.member.add", "userGroup.member.remove"}
    add_audit = audits["userGroup.member.add"]
    assert add_audit["target"] == str(group_id)
    assert add_audit["actor"] == ADMIN.subject
    assert add_audit["outcome"] == "success"
    assert add_audit["correlation_id"] == "corr-admin-add"
    remove_audit = audits["userGroup.member.remove"]
    assert remove_audit["target"] == str(group_id)
    assert remove_audit["actor"] == ADMIN.subject
    assert remove_audit["outcome"] == "success"
    assert remove_audit["correlation_id"] == "corr-admin-remove"


# ---------------------------------------------------------------------------
# Idempotency: same-key replay and new-key duplicate
# ---------------------------------------------------------------------------


def test_same_key_replay_returns_original_status_body_and_writes_once(
    moto_table: str,
    dsql: FakeDSQL,
    group_policy: GroupPolicyClient,
    as_caller: Any,
) -> None:
    """Replaying the add with the same Idempotency-Key returns the original
    status/body/Location, stamps the current correlation id, and performs no
    second write or audit."""
    _seed_active_user(dsql, "pm-2")
    group_id = _seed_group(dsql)
    as_caller(GROUP_ADMIN)

    first = handler(
        _member_event(
            group_id,
            "pm-2",
            key="key-member-replay",
            correlation="corr-first",
        ),
        FakeLambdaContext(),
    )
    second = handler(
        _member_event(
            group_id,
            "pm-2",
            key="key-member-replay",
            correlation="corr-second",
        ),
        FakeLambdaContext(),
    )
    assert first["statusCode"] == 201
    assert second["statusCode"] == 201
    first_body = json.loads(first["body"])
    second_body = json.loads(second["body"])
    assert first_body == second_body
    assert first["headers"]["location"] == first_body["href"]
    assert second["headers"]["location"] == first_body["href"]
    # The factory stamps the current request's correlation id on the replay.
    assert first["headers"]["x-correlation-id"] == "corr-first"
    assert second["headers"]["x-correlation-id"] == "corr-second"

    assert len(_member_rows(dsql)) == 1
    audits = _audit_rows(dsql)
    assert len(audits) == 1
    assert audits[0]["action"] == "userGroup.member.add"
    assert audits[0]["correlation_id"] == "corr-first"


def test_delete_same_key_replay_returns_204_and_writes_once(
    moto_table: str,
    dsql: FakeDSQL,
    group_policy: GroupPolicyClient,
    as_caller: Any,
) -> None:
    """Replaying the remove with the same Idempotency-Key returns 204 again
    with the current correlation id and writes a single audit row."""
    group_id = _seed_group(dsql)
    member_id = dsql.seed_user_group_member(group_id, "pm-2")
    as_caller(GROUP_ADMIN)

    first = handler(
        _delete_event(member_id, key="key-remove-replay", correlation="corr-del-1"),
        FakeLambdaContext(),
    )
    second = handler(
        _delete_event(member_id, key="key-remove-replay", correlation="corr-del-2"),
        FakeLambdaContext(),
    )
    assert first["statusCode"] == 204
    assert second["statusCode"] == 204
    assert first["headers"]["x-correlation-id"] == "corr-del-1"
    assert second["headers"]["x-correlation-id"] == "corr-del-2"

    assert _member_rows(dsql) == []
    audits = _audit_rows(dsql)
    assert len(audits) == 1
    assert audits[0]["action"] == "userGroup.member.remove"
    assert audits[0]["correlation_id"] == "corr-del-1"


def test_existing_member_with_new_key_is_409(
    moto_table: str,
    dsql: FakeDSQL,
    group_policy: GroupPolicyClient,
    as_caller: Any,
) -> None:
    """Adding an existing member with a new Idempotency-Key is 409 Conflict
    with no second membership and no audit row for the conflict."""
    _seed_active_user(dsql, "pm-2")
    group_id = _seed_group(dsql)
    as_caller(GROUP_ADMIN)

    first = handler(
        _member_event(group_id, "pm-2", key="key-new-1"), FakeLambdaContext()
    )
    second = handler(
        _member_event(group_id, "pm-2", key="key-new-2"), FakeLambdaContext()
    )
    assert first["statusCode"] == 201
    assert second["statusCode"] == 409
    body = json.loads(second["body"])
    assert body["code"]
    assert body["reason"] == "Conflict"
    assert "id" not in body

    assert len(_member_rows(dsql)) == 1
    assert [row["action"] for row in _audit_rows(dsql)] == ["userGroup.member.add"]


def test_invalid_payload_twice_with_same_key_writes_nothing(
    moto_table: str,
    dsql: FakeDSQL,
    group_policy: GroupPolicyClient,
    as_caller: Any,
) -> None:
    """An invalid payload submitted twice with the same Idempotency-Key is
    400 both times (a failed command does not consume its key) and records no
    membership or audit row."""
    _seed_active_user(dsql, "pm-2")
    group_id = _seed_group(dsql)
    as_caller(ADMIN)
    event = make_api_event(
        method="POST",
        path=MEMBER_PATH,
        body={"group": {"id": str(group_id)}, "user": {"id": "ghost"}},
        headers={
            "Idempotency-Key": "key-invalid-twice",
            "X-Correlation-Id": "corr-invalid",
        },
    )
    first = handler(event, FakeLambdaContext())
    second = handler(event, FakeLambdaContext())
    assert first["statusCode"] == 400
    assert second["statusCode"] == 400
    assert json.loads(first["body"])["reason"] == "InvalidInput"
    assert json.loads(second["body"])["reason"] == "InvalidInput"
    assert _member_rows(dsql) == []
    assert _audit_rows(dsql) == []


# ---------------------------------------------------------------------------
# Validation: unknown/disabled user, malformed payloads
# ---------------------------------------------------------------------------


def test_unknown_user_is_400_with_no_row_and_no_audit(
    dsql: FakeDSQL, group_policy: GroupPolicyClient
) -> None:
    """An unknown user (`ghost`) is 400 InvalidInput: no membership row and no
    audit row are written."""
    group_id = _seed_group(dsql)
    with use_caller(GROUP_ADMIN), pytest.raises(TmfApiError) as exc_info:
        create_user_group_member(
            _request(
                "POST",
                MEMBER_PATH,
                body={"group": {"id": str(group_id)}, "user": {"id": "ghost"}},
            )
        )
    assert exc_info.value.kind is TmfErrorKind.VALIDATION
    assert exc_info.value.reason == "InvalidInput"
    assert _member_rows(dsql) == []
    assert _audit_rows(dsql) == []


def test_disabled_user_is_400_with_no_row(
    dsql: FakeDSQL, group_policy: GroupPolicyClient
) -> None:
    """A disabled user (`status = 'disabled'`) is not an existing active user:
    400 InvalidInput with no row."""
    _seed_active_user(dsql, "pm-disabled", status="disabled")
    group_id = _seed_group(dsql)
    with use_caller(GROUP_ADMIN), pytest.raises(TmfApiError) as exc_info:
        create_user_group_member(
            _request(
                "POST",
                MEMBER_PATH,
                body={
                    "group": {"id": str(group_id)},
                    "user": {"id": "pm-disabled"},
                },
            )
        )
    assert exc_info.value.kind is TmfErrorKind.VALIDATION
    assert exc_info.value.reason == "InvalidInput"
    assert _member_rows(dsql) == []
    assert _audit_rows(dsql) == []


def test_invalid_payload_variants_are_400_and_write_nothing(
    dsql: FakeDSQL, group_policy: GroupPolicyClient
) -> None:
    """Malformed bodies, missing/empty/whitespace ids, wrong types, extra
    fields, null references and a malformed group id are all 400 InvalidInput
    for an admin, with nothing written."""
    _seed_active_user(dsql, "pm-2")
    group_id = _seed_group(dsql)
    variants: list[Any] = [
        {"group": {"id": str(group_id)}, "user": {}},
        {"group": {"id": str(group_id)}, "user": {"id": ""}},
        {"group": {"id": str(group_id)}, "user": {"id": "   "}},
        {"group": {"id": str(group_id)}, "user": {"id": 7}},
        {"group": {"id": str(group_id)}, "user": {"id": "pm-2"}, "id": "forged"},
        {"group": {"id": "not-a-uuid"}, "user": {"id": "pm-2"}},
        {"group": None, "user": {"id": "pm-2"}},
        {"group": {"id": str(group_id)}, "user": None},
        None,
    ]
    with use_caller(ADMIN):
        for body in variants:
            with pytest.raises(TmfApiError) as exc_info:
                create_user_group_member(_request("POST", MEMBER_PATH, body=body))
            assert exc_info.value.kind is TmfErrorKind.VALIDATION
            assert exc_info.value.reason == "InvalidInput"
    assert _member_rows(dsql) == []
    assert _audit_rows(dsql) == []


def test_malformed_body_without_group_id_is_403_for_non_admin_400_for_admin(
    dsql: FakeDSQL, group_policy: GroupPolicyClient
) -> None:
    """Cedar decides before validation: a malformed body with no group id is
    denied 403 for a non-admin (no targetGroup -> permit fails) and reaches
    the 400 InvalidInput parse for an admin."""
    own_group_id = _seed_group(dsql)
    _seed_active_user(dsql, "pm-2")

    with use_caller(GROUP_ADMIN), pytest.raises(TmfApiError) as exc_info:
        create_user_group_member(
            _request("POST", MEMBER_PATH, body={"user": {"id": "pm-2"}})
        )
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION
    calls = group_policy.calls
    assert len(calls) == 1
    assert "targetGroup" not in calls[0]["context"]
    assert calls[0]["context"]["administeredGroups"] == {
        "set": [{"string": str(own_group_id)}]
    }
    assert dsql.sql_for("INSERT INTO identity_user_group_member") == []
    assert dsql.sql_for("UPDATE identity_user_group") == []
    assert _member_rows(dsql) == []
    audits = _audit_rows(dsql)
    assert len(audits) == 1
    assert audits[0]["action"] == "request.denied"
    assert audits[0]["target"] == "UserGroupMember"
    assert audits[0]["outcome"] == "denied"

    with use_caller(ADMIN), pytest.raises(TmfApiError) as admin_exc:
        create_user_group_member(
            _request("POST", MEMBER_PATH, body={"user": {"id": "pm-2"}})
        )
    assert admin_exc.value.kind is TmfErrorKind.VALIDATION
    assert admin_exc.value.reason == "InvalidInput"
    assert _member_rows(dsql) == []


# ---------------------------------------------------------------------------
# Admin: 404 for an unknown group / unknown membership
# ---------------------------------------------------------------------------


def test_admin_add_to_unknown_group_is_404_with_no_audit(
    dsql: FakeDSQL, group_policy: GroupPolicyClient
) -> None:
    """A platform admin adding to an unknown group id is 404 NotFound with no
    membership and no audit row."""
    _seed_active_user(dsql, "pm-2")
    unknown_group = uuid.uuid4()
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        create_user_group_member(
            _request(
                "POST",
                MEMBER_PATH,
                body={
                    "group": {"id": str(unknown_group)},
                    "user": {"id": "pm-2"},
                },
            )
        )
    assert exc_info.value.kind is TmfErrorKind.NOT_FOUND
    assert _member_rows(dsql) == []
    assert _audit_rows(dsql) == []


def test_admin_removing_non_member_is_404_with_no_audit(
    dsql: FakeDSQL, group_policy: GroupPolicyClient
) -> None:
    """Removing a non-member (an unknown membership id) is 404 NotFound for an
    admin, with no audit row and no targetGroup in the Cedar context."""
    _seed_group(dsql)
    missing = uuid.uuid4()
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        delete_user_group_member(_request("DELETE", f"{MEMBER_PATH}/{missing}"))
    assert exc_info.value.kind is TmfErrorKind.NOT_FOUND
    assert _audit_rows(dsql) == []
    calls = group_policy.calls
    assert len(calls) == 1
    assert calls[0]["action"]["actionId"] == "manageGroupMembership"
    assert calls[0]["resource"] == {
        "entityType": "UserGroupMember",
        "entityId": str(missing),
    }
    assert "targetGroup" not in calls[0]["context"]


def test_remove_malformed_member_id_is_404(
    dsql: FakeDSQL, group_policy: GroupPolicyClient
) -> None:
    """A malformed membership id in the path is a 404 (no such resource
    shape), before any Cedar call."""
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        delete_user_group_member(_request("DELETE", f"{MEMBER_PATH}/not-a-uuid"))
    assert exc_info.value.kind is TmfErrorKind.NOT_FOUND
    assert group_policy.calls == []
    assert _audit_rows(dsql) == []


# ---------------------------------------------------------------------------
# Group-admin isolation (no existence oracle, deny before load)
# ---------------------------------------------------------------------------


def test_non_admin_removing_unknown_or_other_group_member_is_403_identically(
    moto_table: str,
    dsql: FakeDSQL,
    group_policy: GroupPolicyClient,
    as_caller: Any,
) -> None:
    """A non-admin removing an unknown membership id and another group's
    membership get the identical 403 body (no existence oracle, no data) and
    the other group's membership is untouched."""
    _seed_group(dsql)
    other_group_id = dsql.seed_user_group("Security PMs", admins=["other-sub"])
    other_member_id = dsql.seed_user_group_member(other_group_id, "pm-2")
    as_caller(GROUP_ADMIN)
    missing = uuid.uuid4()

    unknown_result = handler(
        _delete_event(missing, key="key-unknown"), FakeLambdaContext()
    )
    other_result = handler(
        _delete_event(other_member_id, key="key-other"), FakeLambdaContext()
    )
    assert unknown_result["statusCode"] == 403
    assert other_result["statusCode"] == 403
    unknown_body = json.loads(unknown_result["body"])
    other_body = json.loads(other_result["body"])
    assert unknown_body == other_body
    assert unknown_body["reason"] == "Forbidden"
    assert unknown_body["code"]
    serialized = json.dumps(unknown_body)
    assert str(other_group_id) not in serialized
    assert str(other_member_id) not in serialized

    # No deletion ran; the other group's membership is still there.
    assert len(_member_rows(dsql)) == 1
    assert str(_member_rows(dsql)[0]["id"]) == str(other_member_id)

    denials = [row for row in _audit_rows(dsql) if row["action"] == "request.denied"]
    assert [row["target"] for row in denials] == [
        f"UserGroupMember:{missing}",
        f"UserGroupMember:{other_member_id}",
    ]
    assert all(row["outcome"] == "denied" for row in denials)
    assert all(row["actor"] == GROUP_ADMIN.subject for row in denials)


def test_group_admin_add_to_non_administered_group_is_403_before_load(
    dsql: FakeDSQL, group_policy: GroupPolicyClient
) -> None:
    """A group admin adding to a group they do not administer is denied 403
    by Cedar before any group/user load or write, with a `request.denied`
    audit row."""
    own_group_id = _seed_group(dsql)
    other_group_id = dsql.seed_user_group("Security PMs", admins=["other-sub"])
    _seed_active_user(dsql, "pm-2")

    with use_caller(GROUP_ADMIN), pytest.raises(TmfApiError) as exc_info:
        create_user_group_member(
            _request(
                "POST",
                MEMBER_PATH,
                body={
                    "group": {"id": str(other_group_id)},
                    "user": {"id": "pm-2"},
                },
            )
        )
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION
    # Denied before any group/user load or write.
    assert dsql.sql_for("FROM identity_user WHERE") == []
    assert dsql.sql_for("FROM identity_user_group WHERE") == []
    assert dsql.sql_for("INSERT INTO identity_user_group_member") == []
    assert dsql.sql_for("UPDATE identity_user_group") == []
    assert _member_rows(dsql) == []

    calls = group_policy.calls
    assert len(calls) == 1
    assert calls[0]["action"]["actionId"] == "manageGroupMembership"
    assert calls[0]["context"]["administeredGroups"] == {
        "set": [{"string": str(own_group_id)}]
    }
    assert calls[0]["context"]["targetGroup"] == {"string": str(other_group_id)}

    audits = _audit_rows(dsql)
    assert len(audits) == 1
    assert audits[0]["action"] == "request.denied"
    assert audits[0]["target"] == "UserGroupMember"
    assert audits[0]["outcome"] == "denied"
    assert audits[0]["actor"] == GROUP_ADMIN.subject


def test_group_admin_add_to_unknown_group_is_403_no_oracle(
    dsql: FakeDSQL, group_policy: GroupPolicyClient
) -> None:
    """A group admin adding to an unknown group id gets 403 before any load —
    the same outcome as a group they do not administer."""
    _seed_group(dsql)
    _seed_active_user(dsql, "pm-2")
    unknown_group = uuid.uuid4()

    with use_caller(GROUP_ADMIN), pytest.raises(TmfApiError) as exc_info:
        create_user_group_member(
            _request(
                "POST",
                MEMBER_PATH,
                body={
                    "group": {"id": str(unknown_group)},
                    "user": {"id": "pm-2"},
                },
            )
        )
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION
    assert dsql.sql_for("FROM identity_user WHERE") == []
    assert dsql.sql_for("FROM identity_user_group WHERE") == []
    assert dsql.sql_for("INSERT INTO identity_user_group_member") == []
    assert dsql.sql_for("UPDATE identity_user_group") == []
    assert _member_rows(dsql) == []
    audits = _audit_rows(dsql)
    assert len(audits) == 1
    assert audits[0]["action"] == "request.denied"
    assert audits[0]["target"] == "UserGroupMember"
    assert audits[0]["outcome"] == "denied"


def test_caller_with_neither_authority_is_403(
    dsql: FakeDSQL, group_policy: GroupPolicyClient
) -> None:
    """An authenticated user with neither `admin` nor any administered group
    is denied 403 by Cedar (empty administeredGroups set) and writes a
    `request.denied` audit row."""
    group_id = _seed_group(dsql)
    _seed_active_user(dsql, "pm-2")

    with use_caller(USER), pytest.raises(TmfApiError) as exc_info:
        create_user_group_member(
            _request(
                "POST",
                MEMBER_PATH,
                body={"group": {"id": str(group_id)}, "user": {"id": "pm-2"}},
            )
        )
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION
    assert _member_rows(dsql) == []
    calls = group_policy.calls
    assert len(calls) == 1
    assert calls[0]["context"]["administeredGroups"] == {"set": []}
    audits = _audit_rows(dsql)
    assert len(audits) == 1
    assert audits[0]["action"] == "request.denied"
    assert audits[0]["target"] == "UserGroupMember"
    assert audits[0]["outcome"] == "denied"


def test_client_token_is_403_on_add_and_remove(
    dsql: FakeDSQL, group_policy: GroupPolicyClient
) -> None:
    """A Client (M2M) token holds no permit for the user-only
    `manageGroupMembership` action: 403 on add and on remove, with no group
    context, no administered-groups read and no change."""
    _seed_active_user(dsql, "pm-2")
    group_id = _seed_group(dsql)
    member_id = dsql.seed_user_group_member(group_id, "pm-2")

    with use_caller(M2M):
        with pytest.raises(TmfApiError) as add_exc:
            create_user_group_member(
                _request(
                    "POST",
                    MEMBER_PATH,
                    body={"group": {"id": str(group_id)}, "user": {"id": "pm-2"}},
                )
            )
        with pytest.raises(TmfApiError) as del_exc:
            delete_user_group_member(_request("DELETE", f"{MEMBER_PATH}/{member_id}"))
    assert add_exc.value.kind is TmfErrorKind.AUTHORIZATION
    assert del_exc.value.kind is TmfErrorKind.AUTHORIZATION

    assert dsql.sql_for("identity_user_group_admin") == []
    assert all(
        "administeredGroups" not in call["context"] for call in group_policy.calls
    )
    assert len(_member_rows(dsql)) == 1
    denials = [row for row in _audit_rows(dsql) if row["action"] == "request.denied"]
    assert [row["target"] for row in denials] == [
        "UserGroupMember",
        f"UserGroupMember:{member_id}",
    ]
    assert all(row["outcome"] == "denied" for row in denials)


# ---------------------------------------------------------------------------
# Fail closed: policy outage
# ---------------------------------------------------------------------------


def test_policy_outage_is_503_with_unavailable_audit_and_no_change(
    dsql: FakeDSQL,
) -> None:
    """A policy-service outage fails closed: 503 PolicyServiceUnavailable,
    one `request.unavailable` audit row, and no membership row."""
    deps.set_vp_client(GroupPolicyClient(outage=True))
    group_id = _seed_group(dsql)
    _seed_active_user(dsql, "pm-2")

    with use_caller(GROUP_ADMIN), pytest.raises(TmfApiError) as exc_info:
        create_user_group_member(
            _request(
                "POST",
                MEMBER_PATH,
                body={"group": {"id": str(group_id)}, "user": {"id": "pm-2"}},
            )
        )
    exc = exc_info.value
    assert exc.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert exc.reason == "PolicyServiceUnavailable"
    assert _member_rows(dsql) == []

    audits = _audit_rows(dsql)
    assert len(audits) == 1
    assert audits[0]["action"] == "request.unavailable"
    assert audits[0]["target"] == "UserGroupMember"
    assert audits[0]["outcome"] == "failed"


# ---------------------------------------------------------------------------
# Serialization / unique backstop / routing
# ---------------------------------------------------------------------------


def test_occ_conflict_retry_rewrites_transaction_and_writes_once(
    dsql: FakeDSQL, group_policy: GroupPolicyClient
) -> None:
    """A simulated OCC conflict (40001) on the write transaction is retried
    as a whole: one membership and one audit row are committed."""
    _seed_active_user(dsql, "pm-2")
    group_id = _seed_group(dsql)
    # Transaction 1 is the group-admin scope resolution; the write
    # transaction is the next one and collides once.
    dsql.inject_occ_conflict(attempt=2)
    with use_caller(GROUP_ADMIN):
        resp = create_user_group_member(
            _request(
                "POST",
                MEMBER_PATH,
                body={"group": {"id": str(group_id)}, "user": {"id": "pm-2"}},
            )
        )
    assert resp.status == 201
    assert len(_member_rows(dsql)) == 1
    assert len(_audit_rows(dsql)) == 1


def test_unique_violation_backstop_maps_to_409(
    moto_table: str,
    dsql: FakeDSQL,
    group_policy: GroupPolicyClient,
    as_caller: Any,
) -> None:
    """A unique-constraint violation (23505) on the membership insert maps to
    409 (the backstop behind the in-transaction duplicate pre-check), with no
    row and no audit row."""
    _seed_active_user(dsql, "pm-2")
    group_id = _seed_group(dsql)
    as_caller(GROUP_ADMIN)
    dsql.inject_unique_violation("INSERT INTO identity_user_group_member")

    result = handler(
        _member_event(group_id, "pm-2", key="key-unique-1"), FakeLambdaContext()
    )
    assert result["statusCode"] == 409
    body = json.loads(result["body"])
    assert body["code"]
    assert body["reason"] == "AlreadyProcessed"
    assert _member_rows(dsql) == []
    assert _audit_rows(dsql) == []


def test_unsupported_method_is_404(
    moto_table: str,
    dsql: FakeDSQL,
    group_policy: GroupPolicyClient,
    as_caller: Any,
) -> None:
    """`userGroupMember` supports POST (add) and DELETE (remove) only; another
    method is a TMF 404."""
    _seed_group(dsql)
    as_caller(ADMIN)
    event = make_api_event(
        method="GET",
        path=MEMBER_PATH,
        headers={"Idempotency-Key": "key-get"},
    )
    result = handler(event, FakeLambdaContext())
    assert result["statusCode"] == 404
    body = json.loads(result["body"])
    assert body["reason"] == "NotFound"


def test_missing_idempotency_key_is_400(
    moto_table: str,
    dsql: FakeDSQL,
    group_policy: GroupPolicyClient,
    as_caller: Any,
) -> None:
    """A command without an Idempotency-Key is rejected 400
    MissingIdempotencyKey before any write."""
    _seed_active_user(dsql, "pm-2")
    group_id = _seed_group(dsql)
    as_caller(GROUP_ADMIN)
    result = handler(_member_event(group_id, "pm-2", key=None), FakeLambdaContext())
    assert result["statusCode"] == 400
    body = json.loads(result["body"])
    assert body["code"]
    assert body["reason"] == "MissingIdempotencyKey"
    assert _member_rows(dsql) == []
    assert _audit_rows(dsql) == []


# ---------------------------------------------------------------------------
# Member display names on POST /userGroupMember
# (assign-projects-through-user-groups 3.2)
# ---------------------------------------------------------------------------


class _FailingConn:
    """Delegates to a FakeDSQL but raises on the named SQL fragments."""

    def __init__(self, conn: FakeDSQL, fail_fragments: tuple[str, ...]) -> None:
        self._conn = conn
        self._fail_fragments = fail_fragments

    def execute(self, sql: str, params: Any = None) -> Any:
        if any(fragment in sql for fragment in self._fail_fragments):
            raise RuntimeError("DSQL unavailable")
        return self._conn.execute(sql, params)

    def transaction(self) -> Any:
        return self._conn.transaction()


class _FailingProvider:
    """Provider whose connection fails on the given SQL fragments."""

    def __init__(self, conn: FakeDSQL, fail_fragments: tuple[str, ...]) -> None:
        self._conn = _FailingConn(conn, fail_fragments)

    def connect(self) -> _FailingConn:
        return self._conn

    def invalidate(self, conn: Any) -> None:
        pass


def test_added_member_carries_display_name_precedence(
    dsql: FakeDSQL, group_policy: GroupPolicyClient
) -> None:
    """``POST /userGroupMember`` returns a ``UserGroupMember`` carrying the
    directory-resolved ``displayName`` (recorded name, else email, else
    identifier), each in one batched ``identity_user`` read."""
    dsql.seed_user(
        "sub-pm-name", email="ignored@example.internal", display_name="  Ann  "
    )
    dsql.seed_user("sub-pm-2", email="pm-2@example.internal")
    dsql.seed_user("sub-pm-noemail", email=None)
    group_id = _seed_group(dsql)

    expected = {
        "sub-pm-name": "Ann",
        "sub-pm-2": "pm-2@example.internal",
        "sub-pm-noemail": "sub-pm-noemail",
    }
    with use_caller(GROUP_ADMIN):
        for user_id, label in expected.items():
            resp = create_user_group_member(
                _request(
                    "POST",
                    MEMBER_PATH,
                    body={"group": {"id": str(group_id)}, "user": {"id": user_id}},
                )
            )
            assert resp.status == 201
            assert resp.body["displayName"] == label
            assert resp.body["user"]["id"] == user_id
            assert set(resp.body) == {
                "id",
                "href",
                "@type",
                "group",
                "user",
                "displayName",
                "addedAt",
            }

    executed = dsql.sql_for("AS display_name")
    assert len(executed) == 3
    for sql, params in executed:
        assert "FROM identity_user u WHERE u.user_id = ANY(%s)" in sql
        assert len(params[0]) == 1


def test_add_member_directory_failure_is_503_and_rolls_back(
    moto_table: str, dsql: FakeDSQL, group_policy: GroupPolicyClient
) -> None:
    """A directory failure while resolving the added member's display name
    fails closed 503 ``ServiceUnavailable`` and rolls the membership and its
    audit row back."""
    _seed_active_user(dsql, "pm-2")
    group_id = _seed_group(dsql)
    deps.set_provider(_FailingProvider(dsql, ("AS display_name",)))
    with use_caller(GROUP_ADMIN), pytest.raises(TmfApiError) as exc_info:
        create_user_group_member(
            _request(
                "POST",
                MEMBER_PATH,
                body={"group": {"id": str(group_id)}, "user": {"id": "pm-2"}},
            )
        )
    assert exc_info.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert exc_info.value.reason == "ServiceUnavailable"
    assert exc_info.value.message == "The identity directory is unreachable"
    assert _member_rows(dsql) == []
    assert _audit_rows(dsql) == []
