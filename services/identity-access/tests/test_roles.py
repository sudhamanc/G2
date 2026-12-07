"""Unit tests for the ``role`` handler (task 4.1).

Covers the task's verify criterion: 201 + ``Location`` + TMF body, 400 invalid
payload, 403 non-admin, duplicate-key idempotency, and the TM-04 merge-patch
allowlist (a PATCH body carrying ``isSystem``/``id`` cannot alter those
fields; a system role's ``name`` is immutable).
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from identity_access_fakedb import FakeDSQL
from galaxy_common.auth import use_caller
from galaxy_common.handler import TmfRequest, parse_request
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from identity_access_principals import ADMIN, PM

from identity_access.roles import create_role, get_role, list_role, patch_role


class FakeLambdaContext:
    function_name = "identity-role-test"

    def get_remaining_time_in_millis(self) -> int:
        return 300000


def _request(
    method: str,
    path: str,
    *,
    body: Any = None,
    headers: dict[str, str] | None = None,
    query_string: str = "",
) -> TmfRequest:
    return parse_request(
        make_api_event(
            method=method,
            path=path,
            body=body,
            headers=headers or {},
            query_string=query_string,
        )
    )


def _seed_role(dsql: FakeDSQL, *, name: str, is_system: bool) -> uuid.UUID:
    role_id = uuid.uuid4()
    dsql.seed(
        "identity_role",
        [
            {
                "id": role_id,
                "name": name,
                "description": "seeded",
                "is_system": is_system,
                "created_at": "2026-12-04T10:00:00+00:00",
                "updated_at": "2026-12-04T10:00:00+00:00",
            }
        ],
    )
    return role_id


# --------------------------------------------------------------------------
# createRole
# --------------------------------------------------------------------------


def test_create_role_201_with_location_and_tmf_body(
    dsql: FakeDSQL, cognito: Any, vp: Any
) -> None:
    with use_caller(ADMIN):
        resp = create_role(
            _request("POST", "/role", body={"name": "field-ops", "description": "Fo"})
        )
    assert resp.status == 201
    assert resp.body["@type"] == "Role"
    assert resp.body["name"] == "field-ops"
    assert resp.body["description"] == "Fo"
    assert resp.headers["Location"] == resp.body["href"]
    # ICA-04: the href/Location use the real route segment (role), not the
    # PascalCase @type — the link resolves against the deployed routes.
    assert resp.body["href"].startswith("/tmf-api/identityAccessManagement/v1/role/")
    assert "/v1/Role/" not in resp.body["href"]
    # The backing Cognito group was created.
    assert "field-ops" in cognito.groups
    # The audit entry was written in the same transaction as the change.
    audits = dsql.tables.get("identity_audit_entry", [])
    assert any(
        a["action"] == "role.create" and a["actor"] == "admin-sub" for a in audits
    )


def test_create_role_invalid_payload_400(dsql: FakeDSQL, cognito: Any, vp: Any) -> None:
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        create_role(_request("POST", "/role", body={"description": "no name"}))
    assert exc_info.value.kind is TmfErrorKind.VALIDATION
    assert dsql.tables.get("identity_role", []) == []


def test_create_role_empty_name_400(dsql: FakeDSQL, cognito: Any, vp: Any) -> None:
    """D-2: the contract's RoleCreate.name minLength=1 — an empty name is a
    schema violation, rejected with a 400 (not accepted with a 201)."""
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        create_role(_request("POST", "/role", body={"name": ""}))
    assert exc_info.value.kind is TmfErrorKind.VALIDATION
    assert dsql.tables.get("identity_role", []) == []


def test_create_role_non_admin_403(dsql: FakeDSQL, cognito: Any, vp: Any) -> None:
    vp.decision = "EXPLICIT_DENY"
    with use_caller(PM), pytest.raises(TmfApiError) as exc_info:
        create_role(_request("POST", "/role", body={"name": "x"}))
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION
    assert dsql.tables.get("identity_role", []) == []
    # The denial is audited by the decision helper.
    audits = dsql.tables.get("identity_audit_entry", [])
    assert any(a["outcome"] == "denied" for a in audits)


def test_create_role_duplicate_idempotency_key(
    moto_table: str,
    dsql: FakeDSQL,
    cognito: Any,
    vp: Any,
    as_caller: Any,
) -> None:
    as_caller(ADMIN)
    from identity_access.roles import handler

    event = make_api_event(
        method="POST",
        path="/role",
        body={"name": "field-ops"},
        headers={"Idempotency-Key": "key-1"},
    )
    first = handler(event, FakeLambdaContext())
    assert first["statusCode"] == 201
    second = handler(event, FakeLambdaContext())
    assert second["statusCode"] == 201
    assert json.loads(first["body"]) == json.loads(second["body"])
    # Exactly one role row — the side effect ran once.
    assert len(dsql.tables.get("identity_role", [])) == 1


# --------------------------------------------------------------------------
# getRole / listRole
# --------------------------------------------------------------------------


def test_get_role_404(dsql: FakeDSQL, cognito: Any, vp: Any) -> None:
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        get_role(_request("GET", f"/role/{uuid.uuid4()}"))
    assert exc_info.value.kind is TmfErrorKind.NOT_FOUND


def test_list_role_paging_headers(dsql: FakeDSQL, cognito: Any, vp: Any) -> None:
    for i in range(3):
        _seed_role(dsql, name=f"role-{i}", is_system=False)
    with use_caller(ADMIN):
        resp = list_role(_request("GET", "/role", query_string="limit=2"))
    assert resp.headers["X-Total-Count"] == "3"
    assert resp.headers["X-Result-Count"] == "2"
    assert len(resp.body) == 2


# --------------------------------------------------------------------------
# patchRole — TM-04 merge-patch allowlist
# --------------------------------------------------------------------------


def test_patch_role_allowlist_applies_name_and_description(
    dsql: FakeDSQL, cognito: Any, vp: Any
) -> None:
    role_id = _seed_role(dsql, name="field-ops", is_system=False)
    with use_caller(ADMIN):
        resp = patch_role(
            _request(
                "PATCH",
                f"/role/{role_id}",
                body={"name": "renamed", "description": "new"},
            )
        )
    assert resp.status == 200
    assert resp.body["name"] == "renamed"
    assert resp.body["description"] == "new"
    # The Cognito group was renamed (1:1 mapping).
    assert "renamed" in cognito.groups


def _seed_role_member(dsql: FakeDSQL, role_id: uuid.UUID, user_sub: str) -> None:
    dsql.seed(
        "identity_user_role",
        [
            {
                "id": uuid.uuid4(),
                "user_id": user_sub,
                "role_id": role_id,
                "assigned_at": "2026-12-04T10:00:00+00:00",
            }
        ],
    )


def test_patch_role_rename_migrates_members_and_removes_old_group(
    dsql: FakeDSQL, cognito: Any, vp: Any
) -> None:
    """The rename sequence migrates every member to the new group, removes
    them from the old group and deletes the old group (1:1 mapping). The
    directory is addressed by username, not by the assignment's sub
    (test-cld-1)."""
    role_id = _seed_role(dsql, name="field-ops", is_system=False)
    _seed_role_member(dsql, role_id, "pm-sub")
    _seed_role_member(dsql, role_id, "other-sub")
    cognito.register_user("pm-sub", "pm-user")
    cognito.register_user("other-sub", "other-user")
    # The directory starts with the old group holding both members.
    cognito.create_group("field-ops")
    cognito.add_user_to_group("field-ops", "pm-user")
    cognito.add_user_to_group("field-ops", "other-user")

    with use_caller(ADMIN):
        resp = patch_role(
            _request("PATCH", f"/role/{role_id}", body={"name": "renamed"})
        )
    assert resp.status == 200
    assert resp.body["name"] == "renamed"
    # Members migrated to the new group…
    assert cognito.memberships.get("renamed") == {"pm-user", "other-user"}
    # …removed from the old group…
    assert not cognito.memberships.get("field-ops")
    # …and the old group is gone (no stale privilege grant).
    assert "field-ops" not in cognito.groups


def test_patch_role_rename_skips_unresolvable_member(
    dsql: FakeDSQL, cognito: Any, vp: Any
) -> None:
    """A member whose sub no longer exists in the directory cannot hold a
    membership: the rename still migrates the resolvable members and deletes
    the old group (test-cld-1)."""
    role_id = _seed_role(dsql, name="field-ops", is_system=False)
    _seed_role_member(dsql, role_id, "pm-sub")
    _seed_role_member(dsql, role_id, "ghost-sub")
    cognito.register_user("pm-sub", "pm-user")
    cognito.create_group("field-ops")
    cognito.add_user_to_group("field-ops", "pm-user")

    with use_caller(ADMIN):
        resp = patch_role(
            _request("PATCH", f"/role/{role_id}", body={"name": "renamed"})
        )
    assert resp.status == 200
    assert cognito.memberships.get("renamed") == {"pm-user"}
    assert "field-ops" not in cognito.groups


def test_patch_role_rename_delete_failure_leaves_no_stale_grant(
    dsql: FakeDSQL, cognito: Any, vp: Any
) -> None:
    """ICA-10 / SR-05 (delete-failure path): if the old-group delete fails,
    the sequence has already migrated every member to the new group **and
    removed them from the old group** — the old group may survive, but empty,
    so no stale privilege grant remains. The failure propagates (contained 500
    at the handler) and a retry of the rename converges."""
    role_id = _seed_role(dsql, name="field-ops", is_system=False)
    _seed_role_member(dsql, role_id, "pm-sub")
    cognito.register_user("pm-sub", "pm-user")
    cognito.create_group("field-ops")
    cognito.add_user_to_group("field-ops", "pm-user")

    def failing_delete(name: str) -> None:
        raise RuntimeError("cognito delete_group unavailable")

    cognito.delete_group = failing_delete  # type: ignore[method-assign]

    with use_caller(ADMIN), pytest.raises(RuntimeError):
        patch_role(_request("PATCH", f"/role/{role_id}", body={"name": "renamed"}))

    # The DSQL row is renamed (the failure is in the directory step)…
    assert dsql.tables["identity_role"][0]["name"] == "renamed"
    # …every member is in the new group…
    assert cognito.memberships.get("renamed") == {"pm-user"}
    # …and the old group holds **no members** — the delete failure cannot
    # leave a stale privilege grant.
    assert not cognito.memberships.get("field-ops")
    assert "field-ops" in cognito.groups  # the group itself survived (empty)


def test_patch_role_rename_same_name_is_a_noop_for_the_directory(
    dsql: FakeDSQL, cognito: Any, vp: Any
) -> None:
    """A PATCH whose name equals the current name must not touch the Cognito
    group (the old group *is* the new group — the rename sequence would
    delete it)."""
    role_id = _seed_role(dsql, name="field-ops", is_system=False)
    _seed_role_member(dsql, role_id, "pm-sub")
    cognito.register_user("pm-sub", "pm-user")
    cognito.create_group("field-ops")
    cognito.add_user_to_group("field-ops", "pm-user")

    with use_caller(ADMIN):
        resp = patch_role(
            _request("PATCH", f"/role/{role_id}", body={"name": "field-ops"})
        )
    assert resp.status == 200
    assert "field-ops" in cognito.groups
    assert cognito.memberships.get("field-ops") == {"pm-user"}


def test_patch_role_tm04_ignores_isSystem_and_id(
    dsql: FakeDSQL, cognito: Any, vp: Any
) -> None:
    """TM-04: a PATCH body carrying isSystem/id cannot alter those fields."""
    role_id = _seed_role(dsql, name="field-ops", is_system=False)
    with use_caller(ADMIN):
        resp = patch_role(
            _request(
                "PATCH",
                f"/role/{role_id}",
                body={
                    "description": "only mutable field applied",
                    "isSystem": True,
                    "id": str(uuid.uuid4()),
                    "@type": "Evil",
                    "createdAt": "1999-01-01T00:00:00Z",
                    "updatedAt": "1999-01-01T00:00:00Z",
                },
            )
        )
    assert resp.status == 200
    assert resp.body["id"] == str(role_id)  # id NOT changed
    assert resp.body["@type"] == "Role"  # @type NOT changed
    assert resp.body.get("isSystem") is not True  # isSystem NOT applied
    assert resp.body["description"] == "only mutable field applied"


def test_patch_role_system_role_name_immutable(
    dsql: FakeDSQL, cognito: Any, vp: Any
) -> None:
    role_id = _seed_role(dsql, name="admin", is_system=True)
    with use_caller(ADMIN):
        resp = patch_role(
            _request(
                "PATCH", f"/role/{role_id}", body={"name": "hacked", "description": "d"}
            )
        )
    assert resp.body["name"] == "admin"  # name NOT applied (system role)
    assert resp.body["description"] == "d"  # description IS applied
