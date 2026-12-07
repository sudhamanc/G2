"""Unit tests for the ``customerAssignment`` handler (task 4.4).

Covers the task's verify criterion: grant/revoke effect on the decision
context, duplicate key → exactly one record, unknown customer → 400 with no
assignment, non-admin 403.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from conftest import FakePolicyClient
from galaxy_common.auth import use_caller
from galaxy_common.handler import TmfRequest, parse_request
from galaxy_common.policy import authorize
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from identity_access_fakedb import FakeDSQL, FakeDSQLProvider
from identity_access_principals import ADMIN, PM

from identity_access.assignments import create_assignment, delete_assignment


class FakeLambdaContext:
    function_name = "identity-assignment-test"

    def get_remaining_time_in_millis(self) -> int:
        return 300000


def _request(method: str, path: str, *, body: Any = None) -> TmfRequest:
    return parse_request(make_api_event(method=method, path=path, body=body))


def _seed_customer(dsql: FakeDSQL, key: str) -> None:
    dsql.seed(
        "identity_demo_customer",
        [{"id": uuid.uuid4(), "customer_key": key, "name": key.title()}],
    )


def test_create_assignment_201_and_grant_effect_on_decision(
    dsql: FakeDSQL, cognito: Any, vp: Any
) -> None:
    _seed_customer(dsql, "customer-b")
    with use_caller(ADMIN):
        resp = create_assignment(
            _request(
                "POST",
                "/customerAssignment",
                body={"user": {"id": "pm-sub"}, "customer": {"id": "customer-b"}},
            )
        )
    assert resp.status == 201
    assert resp.body["@type"] == "CustomerAssignment"
    assert resp.body["user"]["id"] == "pm-sub"
    assert resp.body["customer"]["id"] == "customer-b"
    assert resp.headers["Location"] == resp.body["href"]
    # ICA-04: the href/Location use the real route segment
    # (customerAssignment), not the PascalCase @type.
    assert resp.body["href"].startswith(
        "/tmf-api/identityAccessManagement/v1/customerAssignment/"
    )
    audits = dsql.tables.get("identity_audit_entry", [])
    assert any(a["action"] == "assignment.create" for a in audits)

    # The grant takes effect for the very next decision: a subsequent
    # authorize() for the PM carries customer-b in assignedCustomers.
    capturing = FakePolicyClient(decision="ALLOW")
    with use_caller(PM):
        authorize(
            action="readDemoRecord",
            resource="DemoRecord",
            resource_id="record-1",
            target_customer="customer-b",
            vp_client=capturing,
            provider=FakeDSQLProvider(dsql),
        )
    assigned = {
        item["string"]
        for item in capturing.calls[0]["context"]["assignedCustomers"]["set"]
    }
    assert "customer-b" in assigned


def test_create_assignment_unknown_customer_400(
    dsql: FakeDSQL, cognito: Any, vp: Any
) -> None:
    # customer-ghost is not in identity_demo_customer → 400, no assignment.
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        create_assignment(
            _request(
                "POST",
                "/customerAssignment",
                body={"user": {"id": "pm-sub"}, "customer": {"id": "customer-ghost"}},
            )
        )
    assert exc_info.value.kind is TmfErrorKind.VALIDATION
    assert dsql.tables.get("identity_customer_assignment", []) == []


def test_create_assignment_duplicate_409(dsql: FakeDSQL, cognito: Any, vp: Any) -> None:
    _seed_customer(dsql, "customer-b")
    dsql.seed(
        "identity_customer_assignment",
        [
            {
                "id": uuid.uuid4(),
                "user_id": "pm-sub",
                "customer_key": "customer-b",
                "assigned_at": "2026-12-04T10:00:00+00:00",
            }
        ],
    )
    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        create_assignment(
            _request(
                "POST",
                "/customerAssignment",
                body={"user": {"id": "pm-sub"}, "customer": {"id": "customer-b"}},
            )
        )
    assert exc_info.value.kind is TmfErrorKind.STATE_CONFLICT


def test_create_assignment_non_admin_403(dsql: FakeDSQL, cognito: Any, vp: Any) -> None:
    _seed_customer(dsql, "customer-b")
    vp.decision = "EXPLICIT_DENY"
    with use_caller(PM), pytest.raises(TmfApiError) as exc_info:
        create_assignment(
            _request(
                "POST",
                "/customerAssignment",
                body={"user": {"id": "pm-sub"}, "customer": {"id": "customer-b"}},
            )
        )
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION
    assert dsql.tables.get("identity_customer_assignment", []) == []


def test_delete_assignment_204_revoke_effect_on_decision(
    dsql: FakeDSQL, cognito: Any, vp: Any
) -> None:
    assignment_id = uuid.uuid4()
    dsql.seed(
        "identity_customer_assignment",
        [
            {
                "id": assignment_id,
                "user_id": "pm-sub",
                "customer_key": "customer-a",
                "assigned_at": "2026-12-04T10:00:00+00:00",
            }
        ],
    )
    with use_caller(ADMIN):
        resp = delete_assignment(
            _request("DELETE", f"/customerAssignment/{assignment_id}")
        )
    assert resp.status == 204
    assert dsql.tables.get("identity_customer_assignment", []) == []

    # The revoke takes effect: the next decision no longer carries customer-a.
    capturing = FakePolicyClient(decision="ALLOW")
    with use_caller(PM):
        authorize(
            action="readDemoRecord",
            resource="DemoRecord",
            resource_id="record-1",
            target_customer="customer-a",
            vp_client=capturing,
            provider=FakeDSQLProvider(dsql),
        )
    assigned = {
        item["string"]
        for item in capturing.calls[0]["context"]["assignedCustomers"]["set"]
    }
    assert "customer-a" not in assigned


def test_create_assignment_duplicate_idempotency_key(
    moto_table: str,
    dsql: FakeDSQL,
    cognito: Any,
    vp: Any,
    as_caller: Any,
) -> None:
    """Duplicate submission with the same Idempotency-Key → same result and
    exactly one assignment record (the side effect runs once)."""
    _seed_customer(dsql, "customer-b")
    as_caller(ADMIN)
    from identity_access.assignments import handler

    event = make_api_event(
        method="POST",
        path="/customerAssignment",
        body={"user": {"id": "pm-sub"}, "customer": {"id": "customer-b"}},
        headers={"Idempotency-Key": "key-assign-1"},
    )
    first = handler(event, FakeLambdaContext())
    assert first["statusCode"] == 201
    second = handler(event, FakeLambdaContext())
    assert second["statusCode"] == 201
    assert json.loads(first["body"]) == json.loads(second["body"])
    assert len(dsql.tables.get("identity_customer_assignment", [])) == 1
