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
from fakedb import FakeDSQL
from galaxy_common.auth import use_caller
from galaxy_common.handler import TmfRequest, parse_request
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from principals import ADMIN, PM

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
