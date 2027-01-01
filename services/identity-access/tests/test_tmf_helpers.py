"""Unit tests for the TMF630 helpers — defects D-1, D-2 and build-1.

D-1: a ``fields=`` selection must still return every **required** property of
the resource schema (TMF630), so it can never produce a schema-violating body.
D-2: ``parse_paging`` rejects schema-violating paging parameters (``offset<0``,
``limit<1``, ``limit>1000``) with a TMF 400 — no silent clamping.
build-1: enum query params (``status``, ``outcome``) and date-time query params
(``createdFrom``/``createdTo``) are validated — an invalid, empty or malformed
value is rejected with a TMF 400 (``parse_request`` keeps blank values so an
empty enum reaches this validation).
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
from identity_access_principals import ADMIN

from identity_access.audit_entries import list_audit_entry
from identity_access.config import API_BASE_PATH
from identity_access.tmf_helpers import (
    apply_fields,
    apply_fields_one,
    parse_paging,
    resource,
    validate_datetime_param,
    validate_enum_param,
)
from identity_access.user_roles import list_user_role
from identity_access.users import list_user


def _request(query_string: str = "") -> TmfRequest:
    return parse_request(
        make_api_event(method="GET", path="/x", query_string=query_string)
    )


# ---------------------------------------------------------------------------
# D-1 — fields= selection keeps every required resource property
# ---------------------------------------------------------------------------


def test_apply_fields_userrole_keeps_required_user_and_role() -> None:
    """The exact D-1 repro: GET /userRole?fields=0 must keep user/role."""
    item = {
        "id": "1",
        "href": "/h",
        "@type": "UserRole",
        "user": {"id": "pm-sub"},
        "role": {"id": "r-1"},
        "assignedAt": "2026-12-04T10:00:00+00:00",
    }
    result = apply_fields([item], _request("fields=0"))
    assert result[0]["user"] == {"id": "pm-sub"}  # required user kept
    assert result[0]["role"] == {"id": "r-1"}  # required role kept
    assert result[0]["id"] == "1"
    assert "assignedAt" not in result[0]  # non-required, non-selected dropped


def test_apply_fields_user_keeps_required_status() -> None:
    """The exact D-1 repro: GET /user?fields=… must keep status."""
    item = {
        "id": "pm-sub",
        "href": "/h",
        "@type": "User",
        "status": "active",
        "email": "pm@example.com",
        "createdAt": "2026-12-04T10:00:00+00:00",
    }
    result = apply_fields([item], _request("fields=email"))
    assert result[0]["status"] == "active"  # required status kept
    assert result[0]["email"] == "pm@example.com"  # selected kept
    assert "createdAt" not in result[0]


def test_apply_fields_role_keeps_required_name() -> None:
    item = {
        "id": "1",
        "href": "/h",
        "@type": "Role",
        "name": "admin",
        "description": "d",
        "isSystem": True,
    }
    result = apply_fields([item], _request("fields=description"))
    assert result[0]["name"] == "admin"  # required name kept
    assert result[0]["description"] == "d"
    assert "isSystem" not in result[0]


def test_apply_fields_audit_entry_keeps_all_required() -> None:
    item = {
        "id": "1",
        "href": "/h",
        "@type": "AuditEntry",
        "actor": "a",
        "actorKind": "user",
        "action": "role.create",
        "target": "t",
        "outcome": "success",
        "correlationId": "c",
        "createdAt": "2026-12-04T10:00:00+00:00",
    }
    result = apply_fields([item], _request("fields=actor"))
    for required in (
        "actor",
        "actorKind",
        "action",
        "target",
        "outcome",
        "correlationId",
        "createdAt",
    ):
        assert required in result[0]


def test_apply_fields_without_fields_returns_items_unchanged() -> None:
    item = {
        "id": "1",
        "href": "/h",
        "@type": "Role",
        "name": "admin",
        "description": "d",
    }
    assert apply_fields([item], _request("")) == [item]


def test_apply_fields_one_keeps_required() -> None:
    item = {
        "id": "u",
        "href": "/h",
        "@type": "User",
        "status": "active",
        "email": "e@x",
    }
    result = apply_fields_one(item, _request("fields=email"))
    assert result["status"] == "active"
    assert result["email"] == "e@x"


def test_list_user_role_fields_selection_keeps_required(
    dsql: FakeDSQL, vp: Any
) -> None:
    """Handler-level D-1 repro: GET /userRole?fields=0 keeps user/role."""
    role_id = uuid.uuid4()
    dsql.seed(
        "identity_user_role",
        [
            {
                "id": uuid.uuid4(),
                "user_id": "pm-sub",
                "role_id": role_id,
                "assigned_at": "2026-12-04T10:00:00+00:00",
            }
        ],
    )
    with use_caller(ADMIN):
        resp = list_user_role(_req("GET", "/userRole", query="fields=0"))
    assert resp.status == 200
    item = resp.body[0]
    assert item["user"]["id"] == "pm-sub"
    assert item["role"]["id"] == str(role_id)


def test_list_user_fields_selection_keeps_status(dsql: FakeDSQL, vp: Any) -> None:
    """Handler-level D-1 repro: GET /user?fields=… keeps status."""
    dsql.seed(
        "identity_user",
        [
            {
                "id": uuid.uuid4(),
                "user_id": "pm-sub",
                "email": "pm@example.com",
                "status": "active",
                "created_at": "2026-12-04T10:00:00+00:00",
                "updated_at": "2026-12-04T10:00:00+00:00",
            }
        ],
    )
    with use_caller(ADMIN):
        resp = list_user(_req("GET", "/user", query="fields=email"))
    assert resp.status == 200
    assert resp.body[0]["status"] == "active"
    assert resp.body[0]["email"] == "pm@example.com"


def _req(method: str, path: str, *, query: str = "") -> TmfRequest:
    return parse_request(make_api_event(method=method, path=path, query_string=query))


# ---------------------------------------------------------------------------
# D-2 — parse_paging rejects schema-violating parameters (no clamping)
# ---------------------------------------------------------------------------


def test_parse_paging_valid_values() -> None:
    assert parse_paging(_request("offset=5&limit=10")) == (5, 10)


def test_parse_paging_defaults() -> None:
    assert parse_paging(_request("")) == (0, 50)


def test_parse_paging_boundary_values_accepted() -> None:
    assert parse_paging(_request("offset=0&limit=1")) == (0, 1)
    assert parse_paging(_request("limit=1000")) == (0, 1000)


def test_parse_paging_rejects_negative_offset() -> None:
    with pytest.raises(TmfApiError) as exc_info:
        parse_paging(_request("offset=-1"))
    assert exc_info.value.kind is TmfErrorKind.VALIDATION


def test_parse_paging_rejects_zero_limit() -> None:
    with pytest.raises(TmfApiError) as exc_info:
        parse_paging(_request("limit=0"))
    assert exc_info.value.kind is TmfErrorKind.VALIDATION


def test_parse_paging_rejects_limit_above_maximum() -> None:
    with pytest.raises(TmfApiError) as exc_info:
        parse_paging(_request("limit=1001"))
    assert exc_info.value.kind is TmfErrorKind.VALIDATION


def test_parse_paging_rejects_non_integer() -> None:
    with pytest.raises(TmfApiError) as exc_info:
        parse_paging(_request("offset=abc"))
    assert exc_info.value.kind is TmfErrorKind.VALIDATION


# ---------------------------------------------------------------------------
# build-1 — enum + date-time query params are validated (reject → 400)
# ---------------------------------------------------------------------------


def test_validate_enum_param_accepts_allowed_and_absent() -> None:
    validate_enum_param({"status": "active"}, "status", ("active", "disabled"))
    validate_enum_param({}, "status", ("active", "disabled"))  # absent → ok


def test_validate_enum_param_rejects_invalid_and_empty() -> None:
    with pytest.raises(TmfApiError) as exc_info:
        validate_enum_param({"status": "bogus"}, "status", ("active", "disabled"))
    assert exc_info.value.kind is TmfErrorKind.VALIDATION
    # An empty value (status=) is present-but-invalid → 400.
    with pytest.raises(TmfApiError) as exc_info:
        validate_enum_param({"status": ""}, "status", ("active", "disabled"))
    assert exc_info.value.kind is TmfErrorKind.VALIDATION


def test_validate_datetime_param_accepts_valid_and_absent() -> None:
    validate_datetime_param({"createdFrom": "2026-12-04T10:00:00Z"}, "createdFrom")
    validate_datetime_param({}, "createdFrom")  # absent → ok


def test_validate_datetime_param_rejects_malformed_and_empty() -> None:
    with pytest.raises(TmfApiError) as exc_info:
        validate_datetime_param({"createdFrom": "2024-01-01T12:99:00Z"}, "createdFrom")
    assert exc_info.value.kind is TmfErrorKind.VALIDATION
    with pytest.raises(TmfApiError) as exc_info:
        validate_datetime_param({"createdFrom": ""}, "createdFrom")
    assert exc_info.value.kind is TmfErrorKind.VALIDATION


def test_list_user_rejects_empty_status_400(dsql: FakeDSQL, vp: Any) -> None:
    """build-1 repro: GET /user?status= (empty enum) → 400, not 200."""
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        list_user(_req("GET", "/user", query="status="))
    assert exc_info.value.kind is TmfErrorKind.VALIDATION


def test_list_user_rejects_invalid_status_400(dsql: FakeDSQL, vp: Any) -> None:
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        list_user(_req("GET", "/user", query="status=bogus"))
    assert exc_info.value.kind is TmfErrorKind.VALIDATION


def test_list_user_accepts_valid_status_200(dsql: FakeDSQL, vp: Any) -> None:
    dsql.seed(
        "identity_user",
        [
            {
                "id": uuid.uuid4(),
                "user_id": "pm-sub",
                "email": "pm@example.com",
                "status": "active",
                "created_at": "2026-12-04T10:00:00+00:00",
                "updated_at": "2026-12-04T10:00:00+00:00",
            }
        ],
    )
    with use_caller(ADMIN):
        resp = list_user(_req("GET", "/user", query="status=active"))
    assert resp.status == 200
    assert [item["id"] for item in resp.body] == ["pm-sub"]


def test_list_audit_entry_rejects_empty_outcome_400(dsql: FakeDSQL, vp: Any) -> None:
    """build-1 repro: GET /auditEntry?outcome= (empty enum) → 400."""
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        list_audit_entry(_req("GET", "/auditEntry", query="outcome="))
    assert exc_info.value.kind is TmfErrorKind.VALIDATION


def test_list_audit_entry_rejects_malformed_created_from_400(
    dsql: FakeDSQL, vp: Any
) -> None:
    """build-1 repro: GET /auditEntry?createdFrom=2024-01-01T12:99:00Z → 400."""
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        list_audit_entry(
            _req("GET", "/auditEntry", query="createdFrom=2024-01-01T12:99:00Z")
        )
    assert exc_info.value.kind is TmfErrorKind.VALIDATION


def test_list_audit_entry_accepts_valid_filters_200(dsql: FakeDSQL, vp: Any) -> None:
    dsql.seed(
        "identity_audit_entry",
        [
            {
                "id": uuid.uuid4(),
                "actor": "admin-sub",
                "actor_kind": "user",
                "action": "role.create",
                "target": "t",
                "outcome": "success",
                "correlation_id": "c",
                "created_at": "2026-12-04T10:00:00+00:00",
            }
        ],
    )
    with use_caller(ADMIN):
        resp = list_audit_entry(
            _req(
                "GET",
                "/auditEntry",
                query="outcome=success&createdFrom=2026-12-04T00:00:00Z",
            )
        )
    assert resp.status == 200
    assert len(resp.body) == 1


# ---------------------------------------------------------------------------
# add-user-groups task 3.1 — group resource route segments + required fields
# ---------------------------------------------------------------------------


def test_resource_user_group_href_uses_user_group_segment() -> None:
    """``UserGroup`` builds its href from the ``/userGroup/{id}`` route."""
    body = resource("UserGroup", "g-1", name="Connectivity PMs")
    assert body["id"] == "g-1"
    assert body["href"] == f"{API_BASE_PATH}/userGroup/g-1"
    assert body["@type"] == "UserGroup"
    assert body["name"] == "Connectivity PMs"


def test_resource_user_group_member_href_uses_user_group_member_segment() -> None:
    """``UserGroupMember`` builds its href from the ``/userGroupMember/{id}``
    route (not the ``userGroup`` segment)."""
    body = resource(
        "UserGroupMember",
        "m-1",
        group={"id": "g-1"},
        user={"id": "pm-2"},
    )
    assert body["id"] == "m-1"
    assert body["href"] == f"{API_BASE_PATH}/userGroupMember/m-1"
    assert body["@type"] == "UserGroupMember"


def test_apply_fields_user_group_keeps_all_required_fields() -> None:
    """``fields=`` never drops a required ``UserGroup`` property."""
    item = {
        "id": "g-1",
        "href": "/h",
        "@type": "UserGroup",
        "name": "Connectivity PMs",
        "administrators": [{"id": "pm-1"}],
        "members": [],
        "coveredCustomers": [{"id": "customer-b"}],
        "createdAt": "2026-12-04T10:00:00+00:00",
    }
    result = apply_fields_one(item, _request("fields=id"))
    for required in ("name", "administrators", "members", "coveredCustomers"):
        assert required in result
    assert "createdAt" not in result


def test_apply_fields_user_group_member_keeps_group_and_user() -> None:
    """``fields=`` keeps the required ``group``/``user`` on a membership."""
    item = {
        "id": "m-1",
        "href": "/h",
        "@type": "UserGroupMember",
        "group": {"id": "g-1"},
        "user": {"id": "pm-2"},
        "addedAt": "2026-12-04T10:00:00+00:00",
    }
    result = apply_fields_one(item, _request("fields=id"))
    assert result["group"] == {"id": "g-1"}
    assert result["user"] == {"id": "pm-2"}
    assert "addedAt" not in result


def test_apply_fields_user_group_authority_keeps_booleans() -> None:
    """``fields=`` keeps the required ``platformAdmin``/``groupAdmin``
    booleans of the authority singleton."""
    item = {
        "id": "authority",
        "href": f"{API_BASE_PATH}/userGroupAuthority",
        "@type": "UserGroupAuthority",
        "platformAdmin": False,
        "groupAdmin": False,
    }
    result = apply_fields_one(item, _request("fields=id"))
    assert result["platformAdmin"] is False
    assert result["groupAdmin"] is False
    assert set(result) == {"id", "href", "@type", "platformAdmin", "groupAdmin"}
