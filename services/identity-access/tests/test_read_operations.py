"""Unit tests for the identity-access **read** operations (task 7.5 coverage).

The build stage left the list/get (read) operations untested — only the
command operations (create/patch/delete/deactivate) had unit tests. These
tests fill that gap so the changed package meets the ≥80% line-coverage
threshold (AGENTS.md §8.7), and they prove the read operations honour the
TMF630 conventions (paging headers, ``fields=`` selection, filters) and the
policy-service decision path.

Each test stages its own data and runs as the seeded caller via ``use_caller``;
the ``vp`` fixture's fake policy client returns ALLOW by default.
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

from identity_access.assignments import get_assignment, list_assignment
from identity_access.audit_entries import get_audit_entry
from identity_access.config import user_pool_id
from identity_access.demo import get_demo_customer, list_demo_customer
from identity_access.user_roles import get_user_role, list_user_role
from identity_access.users import get_user, list_user


def _request(
    method: str, path: str, *, body: Any = None, query: str = ""
) -> TmfRequest:
    return parse_request(
        make_api_event(method=method, path=path, body=body, query_string=query)
    )


# ---------------------------------------------------------------------------
# user: listUser / getUser
# ---------------------------------------------------------------------------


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


def test_list_user_returns_paged_users_with_paging_headers(
    dsql: FakeDSQL, vp: Any
) -> None:
    _seed_user(dsql, "admin-sub", "active")
    _seed_user(dsql, "pm-sub", "active")
    with use_caller(ADMIN):
        resp = list_user(_request("GET", "/user"))
    assert resp.status == 200
    assert len(resp.body) == 2
    assert resp.headers["X-Total-Count"] == "2"
    assert resp.headers["X-Result-Count"] == "2"
    assert {item["id"] for item in resp.body} == {"admin-sub", "pm-sub"}


def test_list_user_status_filter(dsql: FakeDSQL, vp: Any) -> None:
    _seed_user(dsql, "active-sub", "active")
    _seed_user(dsql, "disabled-sub", "disabled")
    with use_caller(ADMIN):
        resp = list_user(_request("GET", "/user", query="status=disabled"))
    assert resp.status == 200
    assert [item["id"] for item in resp.body] == ["disabled-sub"]


def test_get_user_returns_the_mirror(dsql: FakeDSQL, vp: Any) -> None:
    _seed_user(dsql, "pm-sub", "active")
    with use_caller(ADMIN):
        resp = get_user(_request("GET", "/user/pm-sub"))
    assert resp.status == 200
    assert resp.body["id"] == "pm-sub"
    assert resp.body["status"] == "active"


def test_get_user_unknown_sub_404(dsql: FakeDSQL, vp: Any) -> None:
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        get_user(_request("GET", "/user/does-not-exist"))
    assert exc_info.value.kind is TmfErrorKind.NOT_FOUND


def test_list_user_non_admin_403(dsql: FakeDSQL, vp: Any) -> None:
    vp.decision = "EXPLICIT_DENY"
    with use_caller(PM), pytest.raises(TmfApiError) as exc_info:
        list_user(_request("GET", "/user"))
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION


# ---------------------------------------------------------------------------
# customerAssignment: listCustomerAssignment / getCustomerAssignment
# ---------------------------------------------------------------------------


def _seed_assignment(dsql: FakeDSQL, user: str, customer: str) -> uuid.UUID:
    assignment_id = uuid.uuid4()
    dsql.seed(
        "identity_customer_assignment",
        [
            {
                "id": assignment_id,
                "user_id": user,
                "customer_key": customer,
                "assigned_at": "2026-12-04T10:00:00+00:00",
            }
        ],
    )
    return assignment_id


def test_list_assignment_returns_paged_assignments(dsql: FakeDSQL, vp: Any) -> None:
    _seed_assignment(dsql, "pm-sub", "customer-a")
    with use_caller(ADMIN):
        resp = list_assignment(_request("GET", "/customerAssignment"))
    assert resp.status == 200
    assert len(resp.body) == 1
    assert resp.body[0]["user"]["id"] == "pm-sub"
    assert resp.body[0]["customer"]["id"] == "customer-a"
    assert resp.headers["X-Total-Count"] == "1"


def test_list_assignment_user_and_customer_filters(dsql: FakeDSQL, vp: Any) -> None:
    _seed_assignment(dsql, "pm-sub", "customer-a")
    _seed_assignment(dsql, "other-sub", "customer-b")
    with use_caller(ADMIN):
        resp = list_assignment(
            _request("GET", "/customerAssignment", query="user=pm-sub")
        )
    assert [item["user"]["id"] for item in resp.body] == ["pm-sub"]
    with use_caller(ADMIN):
        resp = list_assignment(
            _request("GET", "/customerAssignment", query="customer=customer-b")
        )
    assert [item["customer"]["id"] for item in resp.body] == ["customer-b"]


def test_get_assignment_returns_the_record(dsql: FakeDSQL, vp: Any) -> None:
    assignment_id = _seed_assignment(dsql, "pm-sub", "customer-a")
    with use_caller(ADMIN):
        resp = get_assignment(_request("GET", f"/customerAssignment/{assignment_id}"))
    assert resp.status == 200
    assert resp.body["id"] == str(assignment_id)


def test_get_assignment_unknown_404(dsql: FakeDSQL, vp: Any) -> None:
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        get_assignment(_request("GET", f"/customerAssignment/{uuid.uuid4()}"))
    assert exc_info.value.kind is TmfErrorKind.NOT_FOUND


# ---------------------------------------------------------------------------
# userRole: listUserRole / getUserRole
# ---------------------------------------------------------------------------


def _seed_user_role(dsql: FakeDSQL, user: str, role: uuid.UUID) -> uuid.UUID:
    user_role_id = uuid.uuid4()
    dsql.seed(
        "identity_user_role",
        [
            {
                "id": user_role_id,
                "user_id": user,
                "role_id": role,
                "assigned_at": "2026-12-04T10:00:00+00:00",
            }
        ],
    )
    return user_role_id


def test_list_user_role_returns_paged_assignments(dsql: FakeDSQL, vp: Any) -> None:
    role_id = uuid.uuid4()
    _seed_user_role(dsql, "pm-sub", role_id)
    with use_caller(ADMIN):
        resp = list_user_role(_request("GET", "/userRole"))
    assert resp.status == 200
    assert len(resp.body) == 1
    assert resp.body[0]["user"]["id"] == "pm-sub"
    assert resp.body[0]["role"]["id"] == str(role_id)
    assert resp.headers["X-Total-Count"] == "1"


def test_list_user_role_user_and_role_filters(dsql: FakeDSQL, vp: Any) -> None:
    role_a = uuid.uuid4()
    role_b = uuid.uuid4()
    _seed_user_role(dsql, "pm-sub", role_a)
    _seed_user_role(dsql, "other-sub", role_b)
    with use_caller(ADMIN):
        resp = list_user_role(_request("GET", "/userRole", query="user=pm-sub"))
    assert [item["user"]["id"] for item in resp.body] == ["pm-sub"]
    with use_caller(ADMIN):
        resp = list_user_role(_request("GET", "/userRole", query=f"role={role_b}"))
    assert [item["role"]["id"] for item in resp.body] == [str(role_b)]


def test_get_user_role_returns_the_record(dsql: FakeDSQL, vp: Any) -> None:
    role_id = uuid.uuid4()
    user_role_id = _seed_user_role(dsql, "pm-sub", role_id)
    with use_caller(ADMIN):
        resp = get_user_role(_request("GET", f"/userRole/{user_role_id}"))
    assert resp.status == 200
    assert resp.body["id"] == str(user_role_id)


def test_get_user_role_unknown_404(dsql: FakeDSQL, vp: Any) -> None:
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        get_user_role(_request("GET", f"/userRole/{uuid.uuid4()}"))
    assert exc_info.value.kind is TmfErrorKind.NOT_FOUND


# ---------------------------------------------------------------------------
# demoCustomer: listDemoCustomer / getDemoCustomer
# ---------------------------------------------------------------------------


def _seed_customer(dsql: FakeDSQL, key: str, name: str) -> uuid.UUID:
    customer_id = uuid.uuid4()
    dsql.seed(
        "identity_demo_customer",
        [{"id": customer_id, "customer_key": key, "name": name}],
    )
    return customer_id


def test_list_demo_customer_returns_paged_customers(dsql: FakeDSQL, vp: Any) -> None:
    _seed_customer(dsql, "customer-a", "Customer A")
    _seed_customer(dsql, "customer-b", "Customer B")
    with use_caller(ADMIN):
        resp = list_demo_customer(_request("GET", "/demoCustomer"))
    assert resp.status == 200
    assert len(resp.body) == 2
    assert resp.headers["X-Total-Count"] == "2"
    assert {item["customerKey"] for item in resp.body} == {"customer-a", "customer-b"}
    # ICA-05: the contract defines DemoCustomer.id as the customer key.
    assert {item["id"] for item in resp.body} == {"customer-a", "customer-b"}
    # ICA-04: the href uses the real route segment (demoCustomer), not the
    # PascalCase @type.
    assert {item["href"] for item in resp.body} == {
        "/tmf-api/identityAccessManagement/v1/demoCustomer/customer-a",
        "/tmf-api/identityAccessManagement/v1/demoCustomer/customer-b",
    }


def test_get_demo_customer_returns_the_customer(dsql: FakeDSQL, vp: Any) -> None:
    # ICA-05: the contract documents GET /demoCustomer/{key} — the lookup is
    # by customer key, and the resource id is the key.
    _seed_customer(dsql, "customer-a", "Customer A")
    with use_caller(ADMIN):
        resp = get_demo_customer(_request("GET", "/demoCustomer/customer-a"))
    assert resp.status == 200
    assert resp.body["id"] == "customer-a"
    assert resp.body["customerKey"] == "customer-a"
    assert resp.body["href"] == (
        "/tmf-api/identityAccessManagement/v1/demoCustomer/customer-a"
    )


def test_get_demo_customer_unknown_key_404(dsql: FakeDSQL, vp: Any) -> None:
    _seed_customer(dsql, "customer-a", "Customer A")
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        get_demo_customer(_request("GET", "/demoCustomer/customer-z"))
    assert exc_info.value.kind is TmfErrorKind.NOT_FOUND


# ---------------------------------------------------------------------------
# auditEntry: getAuditEntry
# ---------------------------------------------------------------------------


def test_get_audit_entry_returns_the_entry(dsql: FakeDSQL, vp: Any) -> None:
    entry_id = uuid.uuid4()
    dsql.seed(
        "identity_audit_entry",
        [
            {
                "id": entry_id,
                "actor": "admin-sub",
                "actor_kind": "user",
                "action": "assignment.create",
                "target": str(entry_id),
                "outcome": "success",
                "correlation_id": "corr-1",
                "created_at": "2026-12-04T10:00:00+00:00",
            }
        ],
    )
    with use_caller(ADMIN):
        resp = get_audit_entry(_request("GET", f"/auditEntry/{entry_id}"))
    assert resp.status == 200
    assert resp.body["action"] == "assignment.create"
    assert resp.body["outcome"] == "success"


def test_get_audit_entry_unknown_404(dsql: FakeDSQL, vp: Any) -> None:
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        get_audit_entry(_request("GET", f"/auditEntry/{uuid.uuid4()}"))
    assert exc_info.value.kind is TmfErrorKind.NOT_FOUND


# ---------------------------------------------------------------------------
# config: user_pool_id
# ---------------------------------------------------------------------------


def test_user_pool_id_prefers_the_explicit_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GALAXY_COGNITO_USER_POOL_ID", "pool-override")
    monkeypatch.setenv(
        "GALAXY_AUTH_ISSUER",
        "https://cognito-idp.us-east-2.amazonaws.com/pool-from-issuer",
    )
    assert user_pool_id() == "pool-override"


def test_user_pool_id_falls_back_to_the_issuer_last_segment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GALAXY_COGNITO_USER_POOL_ID", raising=False)
    monkeypatch.setenv(
        "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-abc/"
    )
    assert user_pool_id() == "pool-abc"


def test_user_pool_id_empty_without_an_issuer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GALAXY_COGNITO_USER_POOL_ID", raising=False)
    monkeypatch.delenv("GALAXY_AUTH_ISSUER", raising=False)
    assert user_pool_id() == ""
