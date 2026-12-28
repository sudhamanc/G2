"""Unit tests for the ``auditEntry`` handler (task 4.5).

Covers the task's verify criterion: admin read, non-admin 403 with no entries,
and denied/failed entries from the decision helper appearing.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from galaxy_common.auth import use_caller
from galaxy_common.handler import TmfRequest, parse_request
from galaxy_common.policy import authorize
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from identity_access_fakedb import FakeDSQL, FakeDSQLProvider
from identity_access_principals import ADMIN, PM

from identity_access import audit_entries
from identity_access.audit_entries import list_audit_entry


def _request(method: str, path: str, *, query_string: str = "") -> TmfRequest:
    return parse_request(
        make_api_event(method=method, path=path, query_string=query_string)
    )


def _seed_audit(
    dsql: FakeDSQL, *, actor: str, action: str, outcome: str, created_at: str
) -> uuid.UUID:
    entry_id = uuid.uuid4()
    dsql.seed(
        "identity_audit_entry",
        [
            {
                "id": entry_id,
                "actor": actor,
                "actor_kind": "user",
                "action": action,
                "target": "t-1",
                "outcome": outcome,
                "correlation_id": "corr-1",
                "created_at": created_at,
            }
        ],
    )
    return entry_id


def test_list_audit_admin_newest_first(dsql: FakeDSQL, cognito: Any, vp: Any) -> None:
    _seed_audit(
        dsql,
        actor="admin-sub",
        action="role.create",
        outcome="success",
        created_at="2026-12-04T10:00:00+00:00",
    )
    _seed_audit(
        dsql,
        actor="pm-sub",
        action="request.denied",
        outcome="denied",
        created_at="2026-12-04T12:00:00+00:00",
    )
    with use_caller(ADMIN):
        resp = list_audit_entry(_request("GET", "/auditEntry"))
    assert resp.status == 200
    # Newest first (12:00 before 10:00).
    assert [item["createdAt"] for item in resp.body] == [
        "2026-12-04T12:00:00+00:00",
        "2026-12-04T10:00:00+00:00",
    ]


def test_list_audit_denied_and_failed_entries_appear(
    dsql: FakeDSQL, cognito: Any, vp: Any
) -> None:
    # A denied request writes a `denied` entry via the decision helper.
    vp.decision = "EXPLICIT_DENY"
    with use_caller(PM), pytest.raises(TmfApiError):
        authorize(
            action="readDemoRecord",
            resource="DemoRecord",
            resource_id="record-1",
            target_customer="customer-b",
            vp_client=vp,
            provider=FakeDSQLProvider(dsql),
        )
    # The admin can now read it.
    vp.decision = "ALLOW"
    with use_caller(ADMIN):
        resp = list_audit_entry(
            _request("GET", "/auditEntry", query_string="outcome=denied")
        )
    assert resp.status == 200
    assert len(resp.body) == 1
    assert resp.body[0]["outcome"] == "denied"
    assert resp.body[0]["actor"] == "pm-sub"


def test_list_audit_non_admin_403_no_entries(
    dsql: FakeDSQL, cognito: Any, vp: Any
) -> None:
    _seed_audit(
        dsql,
        actor="admin-sub",
        action="role.create",
        outcome="success",
        created_at="2026-12-04T10:00:00+00:00",
    )
    vp.decision = "EXPLICIT_DENY"  # Cedar: no policy permits readAudit for a PM
    with use_caller(PM), pytest.raises(TmfApiError) as exc_info:
        list_audit_entry(_request("GET", "/auditEntry"))
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION
    # No entries are returned (the decision is raised before any read).


def test_list_audit_filters(dsql: FakeDSQL, cognito: Any, vp: Any) -> None:
    _seed_audit(
        dsql,
        actor="admin-sub",
        action="role.create",
        outcome="success",
        created_at="2026-12-04T10:00:00+00:00",
    )
    _seed_audit(
        dsql,
        actor="pm-sub",
        action="request.denied",
        outcome="denied",
        created_at="2026-12-04T11:00:00+00:00",
    )
    _seed_audit(
        dsql,
        actor="pm-sub",
        action="request.unavailable",
        outcome="failed",
        created_at="2026-12-04T12:00:00+00:00",
    )
    with use_caller(ADMIN):
        by_actor = list_audit_entry(
            _request("GET", "/auditEntry", query_string="actor=pm-sub")
        )
        by_outcome = list_audit_entry(
            _request("GET", "/auditEntry", query_string="outcome=failed")
        )
        window = list_audit_entry(
            _request(
                "GET",
                "/auditEntry",
                query_string="createdFrom=2026-12-04T11:00:00%2B00:00&createdTo=2026-12-04T12:00:00%2B00:00",
            )
        )
    assert len(by_actor.body) == 2
    assert len(by_outcome.body) == 1
    assert by_outcome.body[0]["outcome"] == "failed"
    # Window [11:00, 12:00] inclusive → the 11:00 and 12:00 entries.
    assert len(window.body) == 2


def test_list_audit_pushes_filters_and_paging_into_sql(
    dsql: FakeDSQL, cognito: Any, vp: Any
) -> None:
    """ICA-09: the keep-all audit trail is never scanned in full — filters run
    as parameterized WHERE conditions on the typed columns (indexes
    0010/0011), ordering is ``created_at DESC`` in SQL, and paging is
    LIMIT/OFFSET. The total comes from a COUNT with the same filters."""
    _seed_audit(
        dsql,
        actor="admin-sub",
        action="role.create",
        outcome="success",
        created_at="2026-12-04T10:00:00+00:00",
    )
    with use_caller(ADMIN):
        resp = list_audit_entry(
            _request(
                "GET",
                "/auditEntry",
                query_string="actor=pm-sub&outcome=denied&limit=10&offset=0",
            )
        )
    assert resp.status == 200
    assert resp.body == []
    assert resp.headers["X-Total-Count"] == "0"

    # The WHERE conditions are fixed literals; the values are parameters.
    filtered = dsql.sql_for("actor = %s AND outcome = %s")
    assert filtered, "expected the actor/outcome filter conditions in SQL"
    assert all(
        params == ("pm-sub", "denied") or params[:2] == ("pm-sub", "denied")
        for _sql, params in filtered
    )
    # Newest-first ordering and bounded paging are in the SQL.
    assert dsql.sql_for("ORDER BY created_at DESC LIMIT %s OFFSET %s")
    # No unfiltered full-table SELECT of the audit table ran.
    full_scan = [
        (sql, params)
        for sql, params in dsql.executed
        if "identity_audit_entry" in sql and "WHERE" not in sql and "COUNT" not in sql
    ]
    assert full_scan == []


# --------------------------------------------------------------------------
# Composed-statement goldens (task 3.12, design §E.1(b)/(f), §E.3)
# --------------------------------------------------------------------------
# Captured from the pre-migration statements (2026-12-26). Every statement
# the audit handler composes through the validated ``galaxy_common.db``
# helpers must render the exact same SQL text; values stay ``%s``-bound.

_AUDIT_COLUMN_LIST = (
    "id, actor, actor_kind, action, target, outcome, correlation_id, created_at"
)
_AUDIT_SELECT_BY_ID_SQL = (
    f"SELECT {_AUDIT_COLUMN_LIST} FROM identity_audit_entry WHERE id = %s"
)
_AUDIT_COUNT_NO_FILTER_SQL = "SELECT COUNT(*) FROM identity_audit_entry"
_AUDIT_LIST_NO_FILTER_SQL = (
    f"SELECT {_AUDIT_COLUMN_LIST} FROM identity_audit_entry "
    "ORDER BY created_at DESC LIMIT %s OFFSET %s"
)
_AUDIT_COUNT_ACTOR_OUTCOME_SQL = (
    "SELECT COUNT(*) FROM identity_audit_entry WHERE actor = %s AND outcome = %s"
)
_AUDIT_LIST_ACTOR_OUTCOME_SQL = (
    f"SELECT {_AUDIT_COLUMN_LIST} FROM identity_audit_entry "
    "WHERE actor = %s AND outcome = %s "
    "ORDER BY created_at DESC LIMIT %s OFFSET %s"
)
_AUDIT_ALL_CONDITIONS_SQL = (
    "actor = %s AND action = %s AND outcome = %s "
    "AND created_at >= %s AND created_at <= %s"
)
_AUDIT_COUNT_ALL_FILTERS_SQL = (
    f"SELECT COUNT(*) FROM identity_audit_entry WHERE {_AUDIT_ALL_CONDITIONS_SQL}"
)
_AUDIT_LIST_ALL_FILTERS_SQL = (
    f"SELECT {_AUDIT_COLUMN_LIST} FROM identity_audit_entry "
    f"WHERE {_AUDIT_ALL_CONDITIONS_SQL} "
    "ORDER BY created_at DESC LIMIT %s OFFSET %s"
)


def test_audit_select_constants_are_byte_identical() -> None:
    """The select constants render the exact pre-migration text."""
    assert audit_entries._SELECT_AUDIT == (
        f"SELECT {_AUDIT_COLUMN_LIST} FROM identity_audit_entry"
    )
    assert audit_entries._SELECT_AUDIT_BY_ID == _AUDIT_SELECT_BY_ID_SQL


def test_list_audit_sql_goldens_are_byte_identical(
    dsql: FakeDSQL, cognito: Any, vp: Any
) -> None:
    with use_caller(ADMIN):
        list_audit_entry(_request("GET", "/auditEntry"))
    assert dsql.sql_for(_AUDIT_COUNT_NO_FILTER_SQL)
    assert dsql.executed[-1] == (_AUDIT_LIST_NO_FILTER_SQL, (50, 0))

    dsql.executed.clear()
    with use_caller(ADMIN):
        list_audit_entry(
            _request(
                "GET",
                "/auditEntry",
                query_string="actor=pm-sub&outcome=denied&limit=10&offset=0",
            )
        )
    assert _AUDIT_COUNT_ACTOR_OUTCOME_SQL in [sql for sql, _ in dsql.executed]
    assert dsql.executed[-1] == (
        _AUDIT_LIST_ACTOR_OUTCOME_SQL,
        ("pm-sub", "denied", 10, 0),
    )

    dsql.executed.clear()
    with use_caller(ADMIN):
        list_audit_entry(
            _request(
                "GET",
                "/auditEntry",
                query_string=(
                    "actor=a&action=b&outcome=denied"
                    "&createdFrom=2026-12-04T10:00:00%2B00:00"
                    "&createdTo=2026-12-04T12:00:00%2B00:00"
                ),
            )
        )
    assert _AUDIT_COUNT_ALL_FILTERS_SQL in [sql for sql, _ in dsql.executed]
    list_sql, list_params = dsql.executed[-1]
    assert list_sql == _AUDIT_LIST_ALL_FILTERS_SQL
    assert list_params[:2] == ("a", "b")
    assert list_params[-2:] == (50, 0)


def test_list_audit_fragments_are_composed_by_validated_helpers(
    monkeypatch: pytest.MonkeyPatch, dsql: FakeDSQL, cognito: Any, vp: Any
) -> None:
    """Task 3.12 (design §E.1(b)): the count/select statements compose through
    ``count_from`` / ``select_from``, so a clause fragment carrying a statement
    terminator is rejected with ``ValueError`` before any SQL text exists (no
    query reaches the connection)."""
    monkeypatch.setattr(
        audit_entries,
        "_AUDIT_CONDITIONS",
        {"actor": "actor = %s; DROP TABLE identity_audit_entry"},
    )
    with use_caller(ADMIN), pytest.raises(ValueError):
        list_audit_entry(_request("GET", "/auditEntry", query_string="actor=x"))
    assert dsql.sql_for("identity_audit_entry") == []
