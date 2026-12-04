"""Unit tests for the ``userRole`` handler (task 4.2).

Covers the task's verify criterion: an assignment reflected in a subsequent
decision (the Cognito group membership a fresh token would carry), the
unique-constraint 409, and non-admin 403.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fakedb import FakeDSQL
from galaxy_common.auth import use_caller
from galaxy_common.handler import TmfRequest, parse_request
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from principals import ADMIN, PM

from identity_access.user_roles import create_user_role, delete_user_role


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


def _seed_role(dsql: FakeDSQL, name: str = "field-ops") -> uuid.UUID:
    role_id = uuid.uuid4()
    dsql.seed(
        "identity_role",
        [{"id": role_id, "name": name, "description": None, "is_system": False}],
    )
    return role_id


def test_create_user_role_201_membership_and_audit(
    dsql: FakeDSQL, cognito: Any, vp: Any
) -> None:
    role_id = _seed_role(dsql)
    with use_caller(ADMIN):
        resp = create_user_role(
            _request(
                "POST",
                "/userRole",
                body={"user": {"id": "pm-sub"}, "role": {"id": str(role_id)}},
            )
        )
    assert resp.status == 201
    assert resp.body["@type"] == "UserRole"
    assert resp.body["user"]["id"] == "pm-sub"
    assert resp.body["role"]["id"] == str(role_id)
    assert resp.headers["Location"] == resp.body["href"]
    # ICA-04: the href/Location use the real route segment (userRole), not
    # the PascalCase @type.
    assert resp.body["href"].startswith(
        "/tmf-api/identityAccessManagement/v1/userRole/"
    )
    # The Cognito group membership a fresh token would carry is granted.
    assert "pm-sub" in cognito.memberships.get("field-ops", set())
    audits = dsql.tables.get("identity_audit_entry", [])
    assert any(
        a["action"] == "userRole.create" and a["actor"] == "admin-sub" for a in audits
    )


def test_create_user_role_unknown_role_404(
    dsql: FakeDSQL, cognito: Any, vp: Any
) -> None:
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        create_user_role(
            _request(
                "POST",
                "/userRole",
                body={"user": {"id": "pm-sub"}, "role": {"id": str(uuid.uuid4())}},
            )
        )
    assert exc_info.value.kind is TmfErrorKind.NOT_FOUND


def test_create_user_role_duplicate_409(dsql: FakeDSQL, cognito: Any, vp: Any) -> None:
    role_id = _seed_role(dsql)
    assignment_id = uuid.uuid4()
    dsql.seed(
        "identity_user_role",
        [{"id": assignment_id, "user_id": "pm-sub", "role_id": role_id}],
    )
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        create_user_role(
            _request(
                "POST",
                "/userRole",
                body={"user": {"id": "pm-sub"}, "role": {"id": str(role_id)}},
            )
        )
    assert exc_info.value.kind is TmfErrorKind.STATE_CONFLICT


def test_create_user_role_non_admin_403(dsql: FakeDSQL, cognito: Any, vp: Any) -> None:
    role_id = _seed_role(dsql)
    vp.decision = "EXPLICIT_DENY"
    with use_caller(PM), pytest.raises(TmfApiError) as exc_info:
        create_user_role(
            _request(
                "POST",
                "/userRole",
                body={"user": {"id": "pm-sub"}, "role": {"id": str(role_id)}},
            )
        )
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION
    assert dsql.tables.get("identity_user_role", []) == []


def test_delete_user_role_204_removes_membership(
    dsql: FakeDSQL, cognito: Any, vp: Any
) -> None:
    role_id = _seed_role(dsql)
    assignment_id = uuid.uuid4()
    dsql.seed(
        "identity_user_role",
        [{"id": assignment_id, "user_id": "pm-sub", "role_id": role_id}],
    )
    cognito.add_user_to_group("field-ops", "pm-sub")
    with use_caller(ADMIN):
        resp = delete_user_role(_request("DELETE", f"/userRole/{assignment_id}"))
    assert resp.status == 204
    assert dsql.tables.get("identity_user_role", []) == []
    assert "pm-sub" not in cognito.memberships.get("field-ops", set())
    audits = dsql.tables.get("identity_audit_entry", [])
    assert any(a["action"] == "userRole.delete" for a in audits)
