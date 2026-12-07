"""Unit tests for the ``user`` handler (task 4.3).

Covers the task's verify criterion: deactivate → ``disabled`` + audit entry,
already-disabled → 409, non-admin 403.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from galaxy_common.auth import use_caller
from galaxy_common.handler import TmfRequest, parse_request
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from identity_access_fakedb import FakeDSQL
from identity_access_principals import ADMIN, PM

from identity_access.users import deactivate_user


def _request(method: str, path: str, *, body: Any = None) -> TmfRequest:
    return parse_request(make_api_event(method=method, path=path, body=body))


def _seed_user(dsql: FakeDSQL, sub: str, status: str) -> None:
    dsql.seed(
        "identity_user",
        [
            {
                "id": uuid.uuid4(),
                "user_id": sub,
                "email": f"{sub}@example.com",
                "status": status,
                "created_at": "2026-12-04T10:00:00+00:00",
                "updated_at": "2026-12-04T10:00:00+00:00",
            }
        ],
    )


def test_deactivate_user_disabled_and_audit(
    dsql: FakeDSQL, cognito: Any, vp: Any
) -> None:
    _seed_user(dsql, "pm-sub", "active")
    # The directory user's username differs from the sub (test-cld-1): the
    # admin call must receive the username, never the sub.
    cognito.register_user("pm-sub", "galaxy-pm")
    with use_caller(ADMIN):
        resp = deactivate_user(_request("POST", "/user/pm-sub/deactivate"))
    assert resp.status == 200
    assert resp.body["@type"] == "User"
    assert resp.body["id"] == "pm-sub"  # the API id is the Cognito sub
    assert resp.body["status"] == "disabled"
    # The directory rejected sign-in — by username, not by sub.
    assert "galaxy-pm" in cognito.disabled
    assert "pm-sub" not in cognito.disabled
    audits = dsql.tables.get("identity_audit_entry", [])
    assert any(
        a["action"] == "user.deactivate" and a["target"] == "pm-sub" for a in audits
    )


def test_deactivate_unknown_sub_404(dsql: FakeDSQL, cognito: Any, vp: Any) -> None:
    """A sub the directory does not know is a 404 — and nothing is written
    (no mirror row, no audit entry, no disable call)."""
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        deactivate_user(_request("POST", "/user/ghost-sub/deactivate"))
    assert exc_info.value.kind is TmfErrorKind.NOT_FOUND
    assert dsql.tables.get("identity_user", []) == []
    assert dsql.tables.get("identity_audit_entry", []) == []
    assert not cognito.disabled


def test_deactivate_already_disabled_409(dsql: FakeDSQL, cognito: Any, vp: Any) -> None:
    _seed_user(dsql, "pm-sub", "disabled")
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        deactivate_user(_request("POST", "/user/pm-sub/deactivate"))
    assert exc_info.value.kind is TmfErrorKind.STATE_CONFLICT
    # The directory was not called again.
    assert "pm-sub" not in cognito.disabled


def test_deactivate_non_admin_403(dsql: FakeDSQL, cognito: Any, vp: Any) -> None:
    _seed_user(dsql, "pm-sub", "active")
    vp.decision = "EXPLICIT_DENY"
    with use_caller(PM), pytest.raises(TmfApiError) as exc_info:
        deactivate_user(_request("POST", "/user/pm-sub/deactivate"))
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION
    assert "pm-sub" not in cognito.disabled


def test_deactivate_creates_mirror_for_unmirrored_user(
    dsql: FakeDSQL, cognito: Any, vp: Any
) -> None:
    # No mirror row: deactivation creates it (status disabled) + audits.
    cognito.register_user("new-sub", "new-user")
    with use_caller(ADMIN):
        resp = deactivate_user(_request("POST", "/user/new-sub/deactivate"))
    assert resp.status == 200
    assert resp.body["status"] == "disabled"
    rows = dsql.tables.get("identity_user", [])
    assert any(
        row["user_id"] == "new-sub" and row["status"] == "disabled" for row in rows
    )
