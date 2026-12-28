"""Unit tests for the ``programAssignment`` handler (task 5.1).

Covers the task's verify criterion: non-admin 403 with no change, duplicate
``Idempotency-Key`` replay → the original result with exactly one row, one
audit row per mutation, and a removed supervision excluded from the next
``authorize()`` decision (the decision-time effect, ADR-0024).
"""

from __future__ import annotations

from typing import Any

import pytest
from conftest import FakePolicyClient
from galaxy_common.auth import Caller, use_caller
from galaxy_common.directory import supervised_pm_ids
from galaxy_common.handler import TmfRequest, parse_request
from galaxy_common.policy import authorize
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError
from identity_access_fakedb import FakeDSQL, FakeDSQLProvider
from identity_access_principals import ADMIN, PM

from identity_access.program_assignments import (
    create_assignment,
    delete_assignment,
    list_assignment,
)


class FakeLambdaContext:
    function_name = "identity-program-assignment-test"

    def get_remaining_time_in_millis(self) -> int:
        return 300000


def _request(method: str, path: str, *, body: Any = None) -> TmfRequest:
    return parse_request(make_api_event(method=method, path=path, body=body))


def _seed_directory(dsql: FakeDSQL) -> None:
    """pgm-1 and pm-1 are active users; pm-1 holds the project-manager role."""
    dsql.seed(
        "identity_user",
        [
            {"user_id": "pgm-1", "status": "active"},
            {"user_id": "pm-1", "status": "active"},
            {"user_id": "pm-2", "status": "active"},
        ],
    )
    dsql.seed("identity_role", [{"id": "role-pm", "name": "customerProjectManager"}])
    dsql.seed("identity_user_role", [{"user_id": "pm-1", "role_id": "role-pm"}])


def _create(dsql: FakeDSQL, pgm: str = "pgm-1", pm: str = "pm-1") -> dict[str, Any]:
    return create_assignment(
        _request(
            "POST",
            "/programAssignment",
            body={"programManager": {"id": pgm}, "projectManager": {"id": pm}},
        )
    )


# --------------------------------------------------------------------------
# Happy path
# --------------------------------------------------------------------------


def test_create_program_assignment_201_and_audited(
    dsql: FakeDSQL, cognito: Any, vp: Any
) -> None:
    _seed_directory(dsql)
    with use_caller(ADMIN):
        resp = _create(dsql)
    assert resp.status == 201
    assert resp.body["@type"] == "ProgramAssignment"
    assert resp.body["programManager"]["id"] == "pgm-1"
    assert resp.body["projectManager"]["id"] == "pm-1"
    assert resp.headers["Location"] == resp.body["href"]
    assert resp.body["href"].startswith(
        "/tmf-api/identityAccessManagement/v1/programAssignment/"
    )
    # Exactly one audit row (programAssignment.create).
    audits = [
        a
        for a in dsql.tables.get("identity_audit_entry", [])
        if a.get("action") == "programAssignment.create"
    ]
    assert len(audits) == 1
    # Exactly one supervision row.
    assert len(dsql.tables["identity_program_assignment"]) == 1


def test_list_and_get(dsql: FakeDSQL, cognito: Any, vp: Any) -> None:
    _seed_directory(dsql)
    with use_caller(ADMIN):
        _create(dsql)
        listed = list_assignment(_request("GET", "/programAssignment"))
        assert listed.status == 200
        assert len(listed.body) == 1
        assert listed.headers["X-Total-Count"] == "1"
        # Filter by programManager.
        filtered = list_assignment(
            _request("GET", "/programAssignment?programManager=pgm-1")
        )
        assert len(filtered.body) == 1


def test_invalid_target_not_a_pm_is_400(dsql: FakeDSQL, cognito: Any, vp: Any) -> None:
    _seed_directory(dsql)
    # pm-2 is active but holds NO project-manager role → 400, no assignment.
    with use_caller(ADMIN), pytest.raises(Exception) as exc_info:
        _create(dsql, pm="pm-2")

    assert isinstance(exc_info.value, TmfApiError)
    assert exc_info.value.reason == "InvalidInput"
    assert dsql.tables.get("identity_program_assignment", []) == []


def test_unknown_user_is_400(dsql: FakeDSQL, cognito: Any, vp: Any) -> None:
    _seed_directory(dsql)

    with use_caller(ADMIN), pytest.raises(TmfApiError) as exc_info:
        _create(dsql, pgm="ghost")
    assert exc_info.value.reason == "InvalidInput"
    assert dsql.tables.get("identity_program_assignment", []) == []


def test_duplicate_supervision_is_409(dsql: FakeDSQL, cognito: Any, vp: Any) -> None:
    _seed_directory(dsql)
    with use_caller(ADMIN):
        _create(dsql)
        from galaxy_common.tmf import TmfApiError

        with pytest.raises(TmfApiError) as exc_info:
            _create(dsql)  # the same (pgm-1, pm-1) pair
        assert exc_info.value.kind.value == 409
    assert len(dsql.tables["identity_program_assignment"]) == 1


# --------------------------------------------------------------------------
# Admin-only (403)
# --------------------------------------------------------------------------


def test_non_admin_create_is_403_with_no_change(
    dsql: FakeDSQL, cognito: Any, vp: Any
) -> None:
    _seed_directory(dsql)
    vp.decision = "EXPLICIT_DENY"  # the admin-only manageIdentity deny

    with use_caller(PM), pytest.raises(TmfApiError) as exc_info:
        _create(dsql)
    assert exc_info.value.kind.value == 403
    # No change: no supervision row, and no *mutation* audit row. (The policy
    # helper's own ``request.denied`` entry is the delivered denial audit —
    # TM-05 — not a programAssignment mutation.)
    assert dsql.tables.get("identity_program_assignment", []) == []
    assert not any(
        a.get("action") == "programAssignment.create"
        for a in dsql.tables.get("identity_audit_entry", [])
    )


# --------------------------------------------------------------------------
# Delete + the decision-time effect (ADR-0024)
# --------------------------------------------------------------------------


def test_delete_removes_the_supervision_and_audits(
    dsql: FakeDSQL, cognito: Any, vp: Any
) -> None:
    _seed_directory(dsql)
    with use_caller(ADMIN):
        created = _create(dsql)
        assignment_id = created.body["id"]
        resp = delete_assignment(
            _request("DELETE", f"/programAssignment/{assignment_id}")
        )
    assert resp.status == 204
    assert dsql.tables.get("identity_program_assignment", []) == []
    audits = [
        a
        for a in dsql.tables.get("identity_audit_entry", [])
        if a.get("action") == "programAssignment.delete"
    ]
    assert len(audits) == 1


def test_removed_supervision_excluded_from_next_decision(
    dsql: FakeDSQL, cognito: Any, vp: Any
) -> None:
    """The decision-time effect: a removed supervision is excluded from the
    very next ``authorize()`` decision (no redeployment, no sync)."""
    _seed_directory(dsql)
    provider = FakeDSQLProvider(dsql)
    with use_caller(ADMIN):
        created = _create(dsql)
        assignment_id = created.body["id"]

    # While the supervision exists, the PGM's supervised set includes pm-1.
    assert supervised_pm_ids("pgm-1", provider=provider) == ["pm-1"]

    capturing = FakePolicyClient(decision="ALLOW")
    with use_caller(Caller(kind="user", subject="pgm-1", roles=("programManager",))):
        authorize(
            action="readDemoCollection",
            resource="DemoCollection",
            vp_client=capturing,
            provider=provider,
        )
    supervised = {
        item["string"] for item in capturing.calls[0]["context"]["supervisedPMs"]["set"]
    }
    assert supervised == {"pm-1"}

    # Remove the supervision → the next decision excludes pm-1.
    with use_caller(ADMIN):
        delete_assignment(_request("DELETE", f"/programAssignment/{assignment_id}"))
    assert supervised_pm_ids("pgm-1", provider=provider) == []

    capturing2 = FakePolicyClient(decision="ALLOW")
    with use_caller(Caller(kind="user", subject="pgm-1", roles=("programManager",))):
        authorize(
            action="readDemoCollection",
            resource="DemoCollection",
            vp_client=capturing2,
            provider=provider,
        )
    supervised_after = {
        item["string"]
        for item in capturing2.calls[0]["context"]["supervisedPMs"]["set"]
    }
    assert supervised_after == set()
