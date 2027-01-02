"""Unit tests for the ``userGroup`` handler (task 3.2 of add-user-groups).

Covers the task's verify criterion: admin create/read/list/rename/delete with
TMF630 paging and ``fields=``; idempotent replay (same status/body/Location,
one write, current correlation id, failed command key not consumed, principal
scoped keys); the group invariants (name trim/case-fold uniqueness, 400
blank/>200, 409 duplicate name, 409 last-admin, 400 unknown/inactive users and
unknown customers, 409 unique backstop); the Cedar authorization boundaries
(admin-only manage, group admin list/read own groups, 403 before any load,
denied/unavailable audits, fail-closed 503); and same-transaction audit rows
with no audit on refused 400/404/409.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from typing import Any

import pytest

# Powertools Metrics shares one metric set across handler modules and flushes
# at 100 entries; the identity-access suite does not set a namespace, so the
# handler tests must set one before any handler module builds its Metrics
# provider (otherwise the 100-entry flush raises SchemaValidationError).
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-identity-test")

from galaxy_common import directory
from galaxy_common.auth import Caller, use_caller
from galaxy_common.handler import parse_request
from galaxy_common.testing import make_api_event
from identity_access_fakedb import FakeDSQL, FakeDSQLProvider
from identity_access_principals import (
    ADMIN,
    GROUP_ADMIN,
    M2M,
    USER,
    GroupPolicyClient,
)

from identity_access import deps, groups
from identity_access import project_management_client as pmc

BASE = "/tmf-api/identityAccessManagement/v1"
GROUP_PATH = f"{BASE}/userGroup"

#: A second admin principal (independent principal-scoped idempotency record).
ADMIN_2 = Caller(kind="user", subject="admin-2-sub", roles=("admin",))

#: The healthy guard-default forwarded token (the as_caller seam bypasses JWT
#: verification, so the handler tests supply a bearer header for the guard).
_DEFAULT_TOKEN_VALUE = "forwarded-admin-token-do-not-leak"
_DEFAULT_AUTHORIZATION = f"Bearer {_DEFAULT_TOKEN_VALUE}"


class FakeLambdaContext:
    function_name = "identity-access-groups-test"

    def get_remaining_time_in_millis(self) -> int:
        return 300000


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


def _send(
    as_caller: Any,
    caller: Caller,
    method: str,
    path: str,
    *,
    body: Any = None,
    query_string: str = "",
    headers: dict[str, str] | None = None,
    key: str | None = None,
    vp_client: GroupPolicyClient | None = None,
) -> dict[str, Any]:
    """Drive the full ``userGroup`` handler for one API Gateway event."""
    deps.set_vp_client(vp_client or GroupPolicyClient())
    as_caller(caller)
    request_headers = dict(headers or {})
    if not any(name.lower() == "authorization" for name in request_headers):
        request_headers["Authorization"] = _DEFAULT_AUTHORIZATION
    if key is not None:
        request_headers["Idempotency-Key"] = key
    event = make_api_event(
        method=method,
        path=path,
        body=body,
        query_string=query_string,
        headers=request_headers,
    )
    return groups.handler(event, FakeLambdaContext())


def _json(result: dict[str, Any]) -> Any:
    return json.loads(result["body"])


def _audit(dsql: FakeDSQL) -> list[dict[str, Any]]:
    return list(dsql.tables.get("identity_audit_entry", []))


def _seed_directory(dsql: FakeDSQL) -> None:
    """Seed the users and customers the group references validate against."""
    dsql.seed(
        "identity_user",
        [
            {"id": uuid.uuid4(), "user_id": "pm-1", "status": "active"},
            {"id": uuid.uuid4(), "user_id": "pm-2", "status": "active"},
            {"id": uuid.uuid4(), "user_id": "pm-3", "status": "active"},
            {"id": uuid.uuid4(), "user_id": "pm-disabled", "status": "disabled"},
        ],
    )
    dsql.seed(
        "identity_demo_customer",
        [
            {"id": uuid.uuid4(), "customer_key": "customer-a", "name": "Customer A"},
            {"id": uuid.uuid4(), "customer_key": "customer-b", "name": "Customer B"},
        ],
    )


# ---------------------------------------------------------------------------
# Admin create / read / list
# ---------------------------------------------------------------------------


def test_admin_creates_user_group_201_location_and_reads_back(
    moto_table: str, dsql: FakeDSQL, as_caller: Any
) -> None:
    """201 + ``Location`` + TMF body; read-back shows name, admins, zero
    members and covered customers; the audit row carries actor, target group,
    outcome and the request's correlation id."""
    _seed_directory(dsql)
    created = _send(
        as_caller,
        ADMIN,
        "POST",
        GROUP_PATH,
        body={
            "name": "Connectivity PMs",
            "administrators": [{"id": "pm-1"}],
            "members": [],
            "coveredCustomers": [{"id": "customer-b"}],
        },
        key="key-create-1",
        headers={"X-Correlation-Id": "corr-create-1"},
    )
    assert created["statusCode"] == 201
    body = _json(created)
    assert body["@type"] == "UserGroup"
    assert body["id"]
    assert body["href"] == f"{GROUP_PATH}/{body['id']}"
    assert body["name"] == "Connectivity PMs"
    assert [a["id"] for a in body["administrators"]] == ["pm-1"]
    assert body["administrators"][0]["@type"] == "User"
    assert body["members"] == []
    assert [c["id"] for c in body["coveredCustomers"]] == ["customer-b"]
    assert created["headers"]["location"] == body["href"]
    assert created["headers"]["x-correlation-id"] == "corr-create-1"

    read = _send(as_caller, ADMIN, "GET", f"{GROUP_PATH}/{body['id']}")
    assert read["statusCode"] == 200
    read_body = _json(read)
    assert read_body["name"] == "Connectivity PMs"
    assert [a["id"] for a in read_body["administrators"]] == ["pm-1"]
    assert read_body["members"] == []
    assert [c["id"] for c in read_body["coveredCustomers"]] == ["customer-b"]

    audits = _audit(dsql)
    assert len(audits) == 1
    assert audits[0]["action"] == "userGroup.create"
    assert audits[0]["target"] == body["id"]
    assert audits[0]["actor"] == ADMIN.subject
    assert audits[0]["outcome"] == "success"
    assert audits[0]["correlation_id"] == "corr-create-1"


def test_admin_lists_groups_with_paging_headers_and_deterministic_order(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """TMF630 paging: ``limit=2`` returns 2 of 3 with the headers; items are
    sorted by ``name_normalized``; the second page returns the rest."""
    dsql.seed_user_group("Zeta PMs", admins=["pm-1"])
    dsql.seed_user_group(
        "Alpha PMs",
        admins=["pm-1"],
        members=["pm-2"],
        covered_customers=["customer-b"],
    )
    dsql.seed_user_group("Beta PMs", admins=["pm-1"])

    result = _send(as_caller, ADMIN, "GET", GROUP_PATH, query_string="limit=2")
    assert result["statusCode"] == 200
    assert result["headers"]["x-total-count"] == "3"
    assert result["headers"]["x-result-count"] == "2"
    items = _json(result)
    assert [item["name"] for item in items] == ["Alpha PMs", "Beta PMs"]
    assert all(item["@type"] == "UserGroup" for item in items)
    assert items[0]["administrators"]
    assert items[0]["members"]
    assert items[0]["coveredCustomers"]

    second = _send(as_caller, ADMIN, "GET", GROUP_PATH, query_string="offset=2&limit=2")
    assert second["statusCode"] == 200
    assert second["headers"]["x-total-count"] == "3"
    assert second["headers"]["x-result-count"] == "1"
    assert [item["name"] for item in _json(second)] == ["Zeta PMs"]


def test_admin_read_group_sorts_administrators_members_and_customers(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """Reads are deterministic: administrators/members by ``user_id``,
    covered customers by ``customer_key``."""
    group_id = dsql.seed_user_group(
        "Connectivity PMs",
        admins=["pm-3", "pm-1", "pm-2"],
        members=["pm-3", "pm-2"],
        covered_customers=["customer-b", "customer-a"],
    )
    result = _send(as_caller, ADMIN, "GET", f"{GROUP_PATH}/{group_id}")
    assert result["statusCode"] == 200
    body = _json(result)
    assert [a["id"] for a in body["administrators"]] == ["pm-1", "pm-2", "pm-3"]
    assert [m["user"]["id"] for m in body["members"]] == ["pm-2", "pm-3"]
    assert [c["id"] for c in body["coveredCustomers"]] == ["customer-a", "customer-b"]
    assert body["createdAt"]
    assert body["updatedAt"]


# ---------------------------------------------------------------------------
# Admin PATCH
# ---------------------------------------------------------------------------


def test_admin_patches_name_admins_and_customers_with_audit_rows(
    moto_table: str, dsql: FakeDSQL, as_caller: Any
) -> None:
    """Rename + admins + customers PATCH: 200, read-back reflects the change,
    one audit row per changed aspect (no members audit), retained admin row
    keeps its id."""
    _seed_directory(dsql)
    group_id = dsql.seed_user_group(
        "Connectivity PMs",
        admins=["pm-1"],
        members=["pm-3"],
        covered_customers=["customer-a"],
    )
    admin_row_id = dsql.tables["identity_user_group_admin"][0]["id"]
    result = _send(
        as_caller,
        ADMIN,
        "PATCH",
        f"{GROUP_PATH}/{group_id}",
        body={
            "name": "Connectivity PMs EU",
            "administrators": [{"id": "pm-1"}, {"id": "pm-2"}],
            "coveredCustomers": [{"id": "customer-a"}, {"id": "customer-b"}],
        },
        key="key-patch-1",
        headers={"X-Correlation-Id": "corr-patch-1"},
    )
    assert result["statusCode"] == 200
    body = _json(result)
    assert body["name"] == "Connectivity PMs EU"
    assert [a["id"] for a in body["administrators"]] == ["pm-1", "pm-2"]
    assert [c["id"] for c in body["coveredCustomers"]] == ["customer-a", "customer-b"]
    assert [m["user"]["id"] for m in body["members"]] == ["pm-3"]

    kept = [
        row
        for row in dsql.tables["identity_user_group_admin"]
        if row["user_id"] == "pm-1"
    ]
    assert kept[0]["id"] == admin_row_id

    audits = _audit(dsql)
    assert [a["action"] for a in audits] == [
        "userGroup.rename",
        "userGroup.admins.update",
        "userGroup.customers.update",
    ]
    assert all(a["target"] == str(group_id) for a in audits)
    assert all(a["actor"] == ADMIN.subject for a in audits)
    assert all(a["outcome"] == "success" for a in audits)
    assert all(a["correlation_id"] == "corr-patch-1" for a in audits)

    read = _send(as_caller, ADMIN, "GET", f"{GROUP_PATH}/{group_id}")
    assert _json(read)["name"] == "Connectivity PMs EU"


def test_admin_patches_members_replaces_set_keeps_retained_ids_and_clears(
    moto_table: str, dsql: FakeDSQL, as_caller: Any
) -> None:
    """A present ``members`` array replaces the set; retained membership keeps
    its id; ``members: []`` clears it; each effective change is audited."""
    _seed_directory(dsql)
    group_id = dsql.seed_user_group(
        "Connectivity PMs", admins=["pm-1"], members=["pm-2", "pm-3"]
    )
    pm2_id = next(
        row["id"]
        for row in dsql.tables["identity_user_group_member"]
        if row["user_id"] == "pm-2"
    )
    first = _send(
        as_caller,
        ADMIN,
        "PATCH",
        f"{GROUP_PATH}/{group_id}",
        body={"members": [{"id": "pm-2"}]},
        key="key-members-1",
    )
    assert first["statusCode"] == 200
    first_body = _json(first)
    assert [m["user"]["id"] for m in first_body["members"]] == ["pm-2"]
    assert first_body["members"][0]["id"] == str(pm2_id)
    assert [row["user_id"] for row in dsql.tables["identity_user_group_member"]] == [
        "pm-2"
    ]

    second = _send(
        as_caller,
        ADMIN,
        "PATCH",
        f"{GROUP_PATH}/{group_id}",
        body={"members": []},
        key="key-members-2",
    )
    assert second["statusCode"] == 200
    assert _json(second)["members"] == []
    assert dsql.tables["identity_user_group_member"] == []

    audits = _audit(dsql)
    assert [a["action"] for a in audits] == [
        "userGroup.members.update",
        "userGroup.members.update",
    ]


def test_admin_patch_with_no_effective_change_returns_200_and_no_audit(
    moto_table: str, dsql: FakeDSQL, as_caller: Any
) -> None:
    """A PATCH that leaves the group unchanged returns 200 and writes no audit
    row (unknown merge-patch members are ignored per RFC 7386)."""
    _seed_directory(dsql)
    group_id = dsql.seed_user_group(
        "Connectivity PMs",
        admins=["pm-1"],
        members=["pm-2"],
        covered_customers=["customer-b"],
    )
    result = _send(
        as_caller,
        ADMIN,
        "PATCH",
        f"{GROUP_PATH}/{group_id}",
        body={
            "name": "  Connectivity PMs  ",
            "administrators": [{"id": "pm-1"}],
            "members": [{"id": "pm-2"}],
            "coveredCustomers": [{"id": "customer-b"}],
            "unused": "ignored",
        },
        key="key-noop-1",
    )
    assert result["statusCode"] == 200
    assert _json(result)["name"] == "Connectivity PMs"
    assert _audit(dsql) == []


def test_admin_patch_administrators_empty_is_409_no_change_no_audit(
    moto_table: str, dsql: FakeDSQL, as_caller: Any
) -> None:
    """Removing the last administrator (``administrators: []``) is 409
    ``Conflict`` with no change and no audit row."""
    _seed_directory(dsql)
    group_id = dsql.seed_user_group(
        "Connectivity PMs", admins=["pm-1"], covered_customers=["customer-b"]
    )
    result = _send(
        as_caller,
        ADMIN,
        "PATCH",
        f"{GROUP_PATH}/{group_id}",
        body={"administrators": []},
        key="key-last-admin-1",
    )
    assert result["statusCode"] == 409
    assert _json(result)["reason"] == "Conflict"
    assert [row["user_id"] for row in dsql.tables["identity_user_group_admin"]] == [
        "pm-1"
    ]
    assert (
        dsql.tables["identity_user_group_customer"][0]["customer_key"] == "customer-b"
    )
    assert _audit(dsql) == []


def test_patch_verifies_at_least_one_administrator_remains_defense_409(
    moto_table: str, dsql: FakeDSQL, as_caller: Any
) -> None:
    """Defense-in-depth: any update on a group that would end with zero
    administrators is refused 409 with no change and no audit row."""
    _seed_directory(dsql)
    group_id = dsql.seed_user_group("Legacy Group", admins=[])
    result = _send(
        as_caller,
        ADMIN,
        "PATCH",
        f"{GROUP_PATH}/{group_id}",
        body={"name": "Renamed Legacy"},
        key="key-zero-admin-1",
    )
    assert result["statusCode"] == 409
    assert _json(result)["reason"] == "Conflict"
    assert dsql.tables["identity_user_group"][0]["name"] == "Legacy Group"
    assert _audit(dsql) == []


def test_patch_rejects_null_and_wrong_types_400_no_change_no_audit(
    moto_table: str, dsql: FakeDSQL, as_caller: Any
) -> None:
    """Merge-patch ``null`` values and malformed reference arrays are 400
    ``InvalidInput`` with no change and no audit row."""
    _seed_directory(dsql)
    group_id = dsql.seed_user_group(
        "Connectivity PMs", admins=["pm-1"], covered_customers=["customer-b"]
    )
    payloads: list[dict[str, Any]] = [
        {"name": None},
        {"administrators": None},
        {"members": None},
        {"coveredCustomers": None},
        {"members": "not-a-list"},
        {"administrators": [{}]},
        {"name": ["not-a-string"]},
        {"administrators": [{"id": ""}]},
    ]
    for index, payload in enumerate(payloads):
        result = _send(
            as_caller,
            ADMIN,
            "PATCH",
            f"{GROUP_PATH}/{group_id}",
            body=payload,
            key=f"key-badpatch-{index}",
        )
        assert result["statusCode"] == 400
        assert _json(result)["reason"] == "InvalidInput"

    assert [row["user_id"] for row in dsql.tables["identity_user_group_admin"]] == [
        "pm-1"
    ]
    assert _audit(dsql) == []


def test_patch_rejects_unknown_user_or_customer_400_no_change_no_audit(
    moto_table: str, dsql: FakeDSQL, as_caller: Any
) -> None:
    """Unknown/disabled users and unknown customers in a PATCH are 400 with no
    change and no audit row."""
    _seed_directory(dsql)
    group_id = dsql.seed_user_group(
        "Connectivity PMs", admins=["pm-1"], covered_customers=["customer-b"]
    )
    payloads: list[dict[str, Any]] = [
        {"administrators": [{"id": "pm-1"}, {"id": "ghost"}]},
        {"members": [{"id": "pm-disabled"}]},
        {"coveredCustomers": [{"id": "customer-ghost"}]},
    ]
    for index, payload in enumerate(payloads):
        result = _send(
            as_caller,
            ADMIN,
            "PATCH",
            f"{GROUP_PATH}/{group_id}",
            body=payload,
            key=f"key-patch-unknown-{index}",
        )
        assert result["statusCode"] == 400
        assert _json(result)["reason"] == "InvalidInput"

    assert [row["user_id"] for row in dsql.tables["identity_user_group_admin"]] == [
        "pm-1"
    ]
    assert dsql.tables["identity_user_group_member"] == []
    assert [
        row["customer_key"] for row in dsql.tables["identity_user_group_customer"]
    ] == ["customer-b"]
    assert _audit(dsql) == []


def test_patch_duplicate_rename_is_409_no_change_no_audit(
    moto_table: str, dsql: FakeDSQL, as_caller: Any
) -> None:
    """Renaming to a name differing only by case/whitespace from another group
    is 409 with no change and no audit row."""
    _seed_directory(dsql)
    dsql.seed_user_group("Connectivity PMs", admins=["pm-1"])
    second = dsql.seed_user_group("Security PMs", admins=["pm-2"])
    result = _send(
        as_caller,
        ADMIN,
        "PATCH",
        f"{GROUP_PATH}/{second}",
        body={"name": "  connectivity pms  "},
        key="key-dup-rename-1",
    )
    assert result["statusCode"] == 409
    assert _json(result)["reason"] == "Conflict"
    assert dsql.tables["identity_user_group"][1]["name"] == "Security PMs"
    assert _audit(dsql) == []


# ---------------------------------------------------------------------------
# Admin DELETE
# ---------------------------------------------------------------------------


def test_admin_deletes_group_204_removes_children_and_audits(
    moto_table: str, dsql: FakeDSQL, as_caller: Any
) -> None:
    """DELETE is 204 with no body, removes the group and all child rows in one
    transaction, writes the audit row, and revokes group coverage."""
    group_id = dsql.seed_user_group(
        "Connectivity PMs",
        admins=["pm-1"],
        members=["pm-2"],
        covered_customers=["customer-b"],
    )
    result = _send(
        as_caller,
        ADMIN,
        "DELETE",
        f"{GROUP_PATH}/{group_id}",
        key="key-delete-1",
        headers={"X-Correlation-Id": "corr-delete-1"},
    )
    assert result["statusCode"] == 204
    assert result["body"] == ""
    assert dsql.tables["identity_user_group"] == []
    assert dsql.tables["identity_user_group_admin"] == []
    assert dsql.tables["identity_user_group_member"] == []
    assert dsql.tables["identity_user_group_customer"] == []
    assert (
        directory.covers_customer("pm-2", "customer-b", provider=FakeDSQLProvider(dsql))
        is False
    )

    after = _send(as_caller, ADMIN, "GET", f"{GROUP_PATH}/{group_id}")
    assert after["statusCode"] == 404

    audits = _audit(dsql)
    assert len(audits) == 1
    assert audits[0]["action"] == "userGroup.delete"
    assert audits[0]["target"] == str(group_id)
    assert audits[0]["actor"] == ADMIN.subject
    assert audits[0]["outcome"] == "success"
    assert audits[0]["correlation_id"] == "corr-delete-1"


# ---------------------------------------------------------------------------
# Create validation and conflicts
# ---------------------------------------------------------------------------


def test_create_rejects_blank_and_over_200_name_400(
    moto_table: str, dsql: FakeDSQL, as_caller: Any
) -> None:
    """Empty, whitespace-only and >200-character names are 400 ``InvalidInput``
    with no group row and no audit row."""
    _seed_directory(dsql)
    for index, name in enumerate(["", "   ", "x" * 201]):
        result = _send(
            as_caller,
            ADMIN,
            "POST",
            GROUP_PATH,
            body={"name": name, "administrators": [{"id": "pm-1"}]},
            key=f"key-name-{index}",
        )
        assert result["statusCode"] == 400
        assert _json(result)["reason"] == "InvalidInput"
    assert dsql.tables["identity_user_group"] == []
    assert _audit(dsql) == []


def test_create_rejects_missing_or_empty_administrators_400(
    moto_table: str, dsql: FakeDSQL, as_caller: Any
) -> None:
    """Missing, empty or null ``administrators`` on create is 400 with no group
    row and no audit row."""
    _seed_directory(dsql)
    payloads: list[dict[str, Any]] = [
        {"name": "Connectivity PMs"},
        {"name": "Connectivity PMs", "administrators": []},
        {"name": "Connectivity PMs", "administrators": None},
    ]
    for index, payload in enumerate(payloads):
        result = _send(
            as_caller,
            ADMIN,
            "POST",
            GROUP_PATH,
            body=payload,
            key=f"key-admins-{index}",
        )
        assert result["statusCode"] == 400
        assert _json(result)["reason"] == "InvalidInput"
    assert dsql.tables["identity_user_group"] == []
    assert _audit(dsql) == []


def test_create_rejects_unknown_or_disabled_user_or_unknown_customer_400(
    moto_table: str, dsql: FakeDSQL, as_caller: Any
) -> None:
    """Unknown/disabled admins or members and unknown customers are 400 with no
    row and no audit row; the message names the first missing id."""
    _seed_directory(dsql)
    payloads: list[dict[str, Any]] = [
        {"name": "Group Ghost Admin", "administrators": [{"id": "ghost"}]},
        {"name": "Group Disabled Admin", "administrators": [{"id": "pm-disabled"}]},
        {
            "name": "Group Ghost Member",
            "administrators": [{"id": "pm-1"}],
            "members": [{"id": "ghost-member"}],
        },
        {
            "name": "Group Ghost Customer",
            "administrators": [{"id": "pm-1"}],
            "coveredCustomers": [{"id": "customer-ghost"}],
        },
    ]
    bodies: list[dict[str, Any]] = []
    for index, payload in enumerate(payloads):
        result = _send(
            as_caller,
            ADMIN,
            "POST",
            GROUP_PATH,
            body=payload,
            key=f"key-unknown-{index}",
        )
        assert result["statusCode"] == 400
        body = _json(result)
        assert body["reason"] == "InvalidInput"
        bodies.append(body)
    assert "ghost" in bodies[0].get("message", "")
    assert "customer-ghost" in bodies[3].get("message", "")
    assert dsql.tables["identity_user_group"] == []
    assert dsql.tables["identity_user_group_admin"] == []
    assert dsql.tables["identity_user_group_member"] == []
    assert dsql.tables["identity_user_group_customer"] == []
    assert _audit(dsql) == []


def test_create_duplicate_name_case_and_whitespace_is_409_no_change(
    moto_table: str, dsql: FakeDSQL, as_caller: Any
) -> None:
    """A name differing only by case and surrounding whitespace from an
    existing group is 409 ``Conflict`` with no new group and no audit row."""
    _seed_directory(dsql)
    dsql.seed_user_group("Connectivity PMs", admins=["pm-1"])
    result = _send(
        as_caller,
        ADMIN,
        "POST",
        GROUP_PATH,
        body={"name": "  connectivity pms ", "administrators": [{"id": "pm-2"}]},
        key="key-dup-1",
    )
    assert result["statusCode"] == 409
    assert _json(result)["reason"] == "Conflict"
    assert len(dsql.tables["identity_user_group"]) == 1
    assert dsql.tables["identity_user_group_admin"][0]["user_id"] == "pm-1"
    assert _audit(dsql) == []


def test_create_dedupes_references_preserving_order(
    moto_table: str, dsql: FakeDSQL, as_caller: Any
) -> None:
    """Duplicate ids inside one payload array collapse preserving order; the
    stored rows hold each id once."""
    _seed_directory(dsql)
    result = _send(
        as_caller,
        ADMIN,
        "POST",
        GROUP_PATH,
        body={
            "name": "Connectivity PMs",
            "administrators": [{"id": "pm-2"}, {"id": "pm-1"}, {"id": "pm-2"}],
            "members": [{"id": "pm-3"}, {"id": "pm-3"}],
            "coveredCustomers": [
                {"id": "customer-b"},
                {"id": "customer-a"},
                {"id": "customer-b"},
            ],
        },
        key="key-dedupe-1",
    )
    assert result["statusCode"] == 201
    body = _json(result)
    assert [a["id"] for a in body["administrators"]] == ["pm-1", "pm-2"]
    assert [m["user"]["id"] for m in body["members"]] == ["pm-3"]
    assert [c["id"] for c in body["coveredCustomers"]] == ["customer-a", "customer-b"]
    assert [row["user_id"] for row in dsql.tables["identity_user_group_admin"]] == [
        "pm-2",
        "pm-1",
    ]
    assert len(dsql.tables["identity_user_group_admin"]) == 2
    assert len(dsql.tables["identity_user_group_member"]) == 1
    assert len(dsql.tables["identity_user_group_customer"]) == 2


def test_create_rejects_more_than_200_references_400(
    moto_table: str, dsql: FakeDSQL, as_caller: Any
) -> None:
    """Payload arrays are bounded to 200 references per write → 400."""
    _seed_directory(dsql)
    too_many = [{"id": "pm-1"} for _ in range(201)]
    result = _send(
        as_caller,
        ADMIN,
        "POST",
        GROUP_PATH,
        body={
            "name": "Too Many",
            "administrators": [{"id": "pm-1"}],
            "coveredCustomers": too_many,
        },
        key="key-bound-1",
    )
    assert result["statusCode"] == 400
    assert _json(result)["reason"] == "InvalidInput"
    assert dsql.tables["identity_user_group"] == []


# ---------------------------------------------------------------------------
# Authorization boundaries
# ---------------------------------------------------------------------------


def test_non_admin_manage_operations_403_denied_audit_no_change(
    moto_table: str, dsql: FakeDSQL, as_caller: Any
) -> None:
    """A group admin cannot create, rename/update or delete a group even when
    they administer it: 403, denied audit row, no change."""
    _seed_directory(dsql)
    group_id = dsql.seed_user_group(
        "Connectivity PMs",
        admins=[GROUP_ADMIN.subject],
        covered_customers=["customer-b"],
    )
    create = _send(
        as_caller,
        GROUP_ADMIN,
        "POST",
        GROUP_PATH,
        body={"name": "Other group", "administrators": [{"id": "pm-2"}]},
        key="key-ga-create",
    )
    assert create["statusCode"] == 403
    assert _json(create)["reason"] == "Forbidden"
    patch = _send(
        as_caller,
        GROUP_ADMIN,
        "PATCH",
        f"{GROUP_PATH}/{group_id}",
        body={"name": "Renamed"},
        key="key-ga-patch",
    )
    assert patch["statusCode"] == 403
    delete = _send(
        as_caller,
        GROUP_ADMIN,
        "DELETE",
        f"{GROUP_PATH}/{group_id}",
        key="key-ga-delete",
    )
    assert delete["statusCode"] == 403

    assert len(dsql.tables["identity_user_group"]) == 1
    assert dsql.tables["identity_user_group"][0]["name"] == "Connectivity PMs"
    assert (
        dsql.tables["identity_user_group_customer"][0]["customer_key"] == "customer-b"
    )
    audits = _audit(dsql)
    assert len(audits) == 3
    assert [a["action"] for a in audits] == [
        "request.denied",
        "request.denied",
        "request.denied",
    ]
    assert [a["target"] for a in audits] == [
        "UserGroup",
        f"UserGroup:{group_id}",
        f"UserGroup:{group_id}",
    ]
    assert all(a["outcome"] == "denied" for a in audits)
    assert all(a["actor"] == GROUP_ADMIN.subject for a in audits)


def test_group_admin_lists_only_administered_groups(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """A group admin's collection is row-filtered to administered groups for
    both the count and the page; another group never appears."""
    own_1 = dsql.seed_user_group(
        "Connectivity PMs",
        admins=[GROUP_ADMIN.subject],
        members=["pm-2"],
        covered_customers=["customer-b"],
    )
    own_2 = dsql.seed_user_group("Security PMs", admins=[GROUP_ADMIN.subject])
    other = dsql.seed_user_group("Other PMs", admins=["other-sub"])
    assert other != own_1 and other != own_2

    result = _send(as_caller, GROUP_ADMIN, "GET", GROUP_PATH, query_string="limit=2")
    assert result["statusCode"] == 200
    assert result["headers"]["x-total-count"] == "2"
    assert result["headers"]["x-result-count"] == "2"
    items = _json(result)
    assert {item["id"] for item in items} == {str(own_1), str(own_2)}
    assert "Other PMs" not in {item["name"] for item in items}
    assert all(
        [a["id"] for a in item["administrators"]] == [GROUP_ADMIN.subject]
        for item in items
    )


def test_group_admin_reads_own_group_and_is_403_on_other_or_unknown_before_load(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """A group admin reads their own group; another group and an unknown id
    are the identical 403 with no data and no group load before the decision."""
    own = dsql.seed_user_group(
        "Connectivity PMs",
        admins=[GROUP_ADMIN.subject],
        members=["pm-2"],
        covered_customers=["customer-b"],
    )
    other = dsql.seed_user_group(
        "Other PMs", admins=["other-sub"], covered_customers=["customer-a"]
    )
    own_read = _send(as_caller, GROUP_ADMIN, "GET", f"{GROUP_PATH}/{own}")
    assert own_read["statusCode"] == 200
    own_body = _json(own_read)
    assert own_body["name"] == "Connectivity PMs"
    assert [c["id"] for c in own_body["coveredCustomers"]] == ["customer-b"]

    dsql.executed.clear()
    other_read = _send(
        as_caller,
        GROUP_ADMIN,
        "GET",
        f"{GROUP_PATH}/{other}",
        headers={"X-Correlation-Id": "corr-ga-other"},
    )
    assert other_read["statusCode"] == 403
    other_body = _json(other_read)
    assert other_body["reason"] == "Forbidden"
    assert "administrators" not in other_body
    assert (
        dsql.sql_for("SELECT id, name, created_at, updated_at FROM identity_user_group")
        == []
    )

    unknown = uuid.uuid4()
    unknown_read = _send(as_caller, GROUP_ADMIN, "GET", f"{GROUP_PATH}/{unknown}")
    assert unknown_read["statusCode"] == 403
    assert _json(unknown_read) == other_body
    assert (
        dsql.sql_for("SELECT id, name, created_at, updated_at FROM identity_user_group")
        == []
    )

    audits = _audit(dsql)
    assert [a["action"] for a in audits] == ["request.denied", "request.denied"]
    assert audits[0]["target"] == f"UserGroup:{other}"
    assert audits[1]["target"] == f"UserGroup:{unknown}"
    assert audits[0]["correlation_id"] == "corr-ga-other"
    assert all(a["outcome"] == "denied" for a in audits)


def test_caller_with_no_authority_list_and_read_403_no_data(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """A caller with neither admin nor group-admin authority gets 403 with no
    group data and a denied audit row on both list and item read."""
    group_id = dsql.seed_user_group("Connectivity PMs", admins=["pm-1"])
    listed = _send(as_caller, USER, "GET", GROUP_PATH)
    assert listed["statusCode"] == 403
    assert _json(listed)["reason"] == "Forbidden"
    assert (
        dsql.sql_for("SELECT id, name, created_at, updated_at FROM identity_user_group")
        == []
    )
    read = _send(as_caller, USER, "GET", f"{GROUP_PATH}/{group_id}")
    assert read["statusCode"] == 403
    assert "administrators" not in _json(read)
    assert (
        dsql.sql_for("SELECT id, name, created_at, updated_at FROM identity_user_group")
        == []
    )
    audits = _audit(dsql)
    assert [a["target"] for a in audits] == [
        "UserGroupCollection",
        f"UserGroup:{group_id}",
    ]
    assert all(a["outcome"] == "denied" for a in audits)
    assert all(a["actor"] == USER.subject for a in audits)


def test_client_token_is_403_on_group_list_and_create(
    moto_table: str, dsql: FakeDSQL, as_caller: Any
) -> None:
    """A Client (M2M) token holds no permit for any group action → 403."""
    listed = _send(as_caller, M2M, "GET", GROUP_PATH)
    assert listed["statusCode"] == 403
    created = _send(
        as_caller,
        M2M,
        "POST",
        GROUP_PATH,
        body={"name": "Connectivity PMs", "administrators": [{"id": "pm-1"}]},
        key="key-m2m-1",
    )
    assert created["statusCode"] == 403
    assert dsql.tables["identity_user_group"] == []


def test_admin_unknown_or_malformed_group_id_is_404_without_audit(
    moto_table: str, dsql: FakeDSQL, as_caller: Any
) -> None:
    """An admin gets 404 for unknown/malformed group ids on GET/PATCH/DELETE,
    with no audit row."""
    _seed_directory(dsql)
    unknown = uuid.uuid4()
    for path in (f"{GROUP_PATH}/{unknown}", f"{GROUP_PATH}/not-a-uuid"):
        result = _send(as_caller, ADMIN, "GET", path)
        assert result["statusCode"] == 404
        assert _json(result)["reason"] == "NotFound"
    patch = _send(
        as_caller,
        ADMIN,
        "PATCH",
        f"{GROUP_PATH}/{unknown}",
        body={"name": "Renamed"},
        key="key-404-patch",
    )
    assert patch["statusCode"] == 404
    malformed_patch = _send(
        as_caller,
        ADMIN,
        "PATCH",
        f"{GROUP_PATH}/not-a-uuid",
        body={"name": "Renamed"},
        key="key-404-patch2",
    )
    assert malformed_patch["statusCode"] == 404
    delete = _send(
        as_caller,
        ADMIN,
        "DELETE",
        f"{GROUP_PATH}/{unknown}",
        key="key-404-delete",
    )
    assert delete["statusCode"] == 404
    malformed_delete = _send(
        as_caller,
        ADMIN,
        "DELETE",
        f"{GROUP_PATH}/not-a-uuid",
        key="key-404-delete2",
    )
    assert malformed_delete["statusCode"] == 404
    assert _audit(dsql) == []


def test_policy_outage_fails_closed_503_no_change_and_unavailable_audit(
    moto_table: str, dsql: FakeDSQL, as_caller: Any
) -> None:
    """A policy-service outage fails closed: 503 ``PolicyServiceUnavailable``,
    no group, one ``request.unavailable`` audit row, current correlation id."""
    _seed_directory(dsql)
    result = _send(
        as_caller,
        ADMIN,
        "POST",
        GROUP_PATH,
        body={"name": "Connectivity PMs", "administrators": [{"id": "pm-1"}]},
        key="key-outage-1",
        vp_client=GroupPolicyClient(outage=True),
        headers={"X-Correlation-Id": "corr-outage-1"},
    )
    assert result["statusCode"] == 503
    assert _json(result)["reason"] == "PolicyServiceUnavailable"
    assert result["headers"]["x-correlation-id"] == "corr-outage-1"
    assert dsql.tables["identity_user_group"] == []
    audits = _audit(dsql)
    assert len(audits) == 1
    assert audits[0]["action"] == "request.unavailable"
    assert audits[0]["target"] == "UserGroup"
    assert audits[0]["outcome"] == "failed"


def test_non_admin_list_policy_outage_fails_closed_503_no_data(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """A group admin's collection decision outage fails closed: 503 with no
    group data and one ``request.unavailable`` audit row."""
    dsql.seed_user_group("Connectivity PMs", admins=[GROUP_ADMIN.subject])
    result = _send(
        as_caller,
        GROUP_ADMIN,
        "GET",
        GROUP_PATH,
        vp_client=GroupPolicyClient(outage=True),
        headers={"X-Correlation-Id": "corr-ga-outage"},
    )
    assert result["statusCode"] == 503
    assert _json(result)["reason"] == "PolicyServiceUnavailable"
    assert _json(result)["code"] == "503"
    assert (
        dsql.sql_for("SELECT id, name, created_at, updated_at FROM identity_user_group")
        == []
    )
    audits = _audit(dsql)
    assert len(audits) == 1
    assert audits[0]["action"] == "request.unavailable"
    assert audits[0]["target"] == "UserGroupCollection"
    assert audits[0]["outcome"] == "failed"
    assert audits[0]["correlation_id"] == "corr-ga-outage"


def test_get_list_with_idempotency_key_is_not_idempotency_wrapped(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """A GET carrying ``Idempotency-Key`` is never wrapped (no DynamoDB
    record, no idempotency table required)."""
    dsql.seed_user_group("Connectivity PMs", admins=["pm-1"])
    result = _send(
        as_caller,
        ADMIN,
        "GET",
        GROUP_PATH,
        headers={"Idempotency-Key": "key-get-1"},
    )
    assert result["statusCode"] == 200
    assert [item["name"] for item in _json(result)] == ["Connectivity PMs"]


# ---------------------------------------------------------------------------
# Audit atomicity and idempotency
# ---------------------------------------------------------------------------


def test_create_audit_write_and_change_commit_in_one_transaction(
    moto_table: str, dsql: FakeDSQL, as_caller: Any
) -> None:
    """When the audit write fails the whole change rolls back (no group row)
    and the handler contains the failure as a 500."""
    _seed_directory(dsql)
    deps.set_provider(_FailingProvider(dsql, ("identity_audit_entry",)))
    result = _send(
        as_caller,
        ADMIN,
        "POST",
        GROUP_PATH,
        body={"name": "Connectivity PMs", "administrators": [{"id": "pm-1"}]},
        key="key-audit-fail-1",
    )
    assert result["statusCode"] == 500
    assert _json(result)["reason"] == "InternalServerError"
    assert dsql.tables["identity_user_group"] == []
    assert dsql.tables["identity_user_group_admin"] == []
    assert _audit(dsql) == []


def test_create_same_idempotency_key_replays_status_body_and_location_once(
    moto_table: str, dsql: FakeDSQL, as_caller: Any
) -> None:
    """A replay with the same key returns the identical status/body/Location
    with the *current* correlation id, performs one write and one audit row."""
    _seed_directory(dsql)
    body = {
        "name": "Connectivity PMs",
        "administrators": [{"id": "pm-1"}],
        "coveredCustomers": [{"id": "customer-b"}],
    }
    first = _send(
        as_caller,
        ADMIN,
        "POST",
        GROUP_PATH,
        body=body,
        key="key-group-1",
        headers={"X-Correlation-Id": "corr-create-1"},
    )
    second = _send(
        as_caller,
        ADMIN,
        "POST",
        GROUP_PATH,
        body=body,
        key="key-group-1",
        headers={"X-Correlation-Id": "corr-create-2"},
    )
    assert first["statusCode"] == 201
    assert second["statusCode"] == 201
    assert _json(first) == _json(second)
    assert first["headers"]["location"] == second["headers"]["location"]
    assert first["headers"]["location"] == _json(first)["href"]
    assert first["headers"]["x-correlation-id"] == "corr-create-1"
    assert second["headers"]["x-correlation-id"] == "corr-create-2"
    assert len(dsql.tables["identity_user_group"]) == 1
    assert len(_audit(dsql)) == 1


def test_failed_command_does_not_consume_idempotency_key(
    moto_table: str, dsql: FakeDSQL, as_caller: Any
) -> None:
    """A failed command (503) deletes its in-progress record, so a retry with
    the same key executes once and succeeds."""
    _seed_directory(dsql)
    body = {"name": "Connectivity PMs", "administrators": [{"id": "pm-1"}]}
    failed = _send(
        as_caller,
        ADMIN,
        "POST",
        GROUP_PATH,
        body=body,
        key="key-retry-1",
        vp_client=GroupPolicyClient(outage=True),
    )
    assert failed["statusCode"] == 503
    retried = _send(as_caller, ADMIN, "POST", GROUP_PATH, body=body, key="key-retry-1")
    assert retried["statusCode"] == 201
    assert len(dsql.tables["identity_user_group"]) == 1
    actions = [a["action"] for a in _audit(dsql)]
    assert actions.count("userGroup.create") == 1


def test_same_key_for_another_principal_gets_independent_record(
    moto_table: str, dsql: FakeDSQL, as_caller: Any
) -> None:
    """Idempotency keys are principal-scoped: another principal with the same
    key value gets an independent record and its own execution."""
    _seed_directory(dsql)
    first = _send(
        as_caller,
        ADMIN,
        "POST",
        GROUP_PATH,
        body={"name": "Connectivity PMs", "administrators": [{"id": "pm-1"}]},
        key="shared-key",
    )
    second = _send(
        as_caller,
        ADMIN_2,
        "POST",
        GROUP_PATH,
        body={"name": "Security PMs", "administrators": [{"id": "pm-2"}]},
        key="shared-key",
    )
    assert first["statusCode"] == 201
    assert second["statusCode"] == 201
    assert _json(first)["name"] == "Connectivity PMs"
    assert _json(second)["name"] == "Security PMs"
    assert len(dsql.tables["identity_user_group"]) == 2


# ---------------------------------------------------------------------------
# Unique backstop, OCC retry, paging/fields validation, missing key
# ---------------------------------------------------------------------------


def test_unique_violation_backstop_maps_to_409_already_processed(
    moto_table: str, dsql: FakeDSQL, as_caller: Any
) -> None:
    """A unique-constraint violation (SQLSTATE 23505) is mapped to 409 with
    reason ``AlreadyProcessed``, no group row and no audit row."""
    _seed_directory(dsql)
    dsql.inject_unique_violation("INSERT INTO identity_user_group")
    result = _send(
        as_caller,
        ADMIN,
        "POST",
        GROUP_PATH,
        body={"name": "Connectivity PMs", "administrators": [{"id": "pm-1"}]},
        key="key-unique-1",
    )
    assert result["statusCode"] == 409
    assert _json(result)["reason"] == "AlreadyProcessed"
    assert dsql.tables["identity_user_group"] == []
    assert _audit(dsql) == []


def test_occ_conflict_retry_revalidates_and_returns_clean_409(
    moto_table: str, dsql: FakeDSQL, as_caller: Any
) -> None:
    """An injected OCC serialization conflict on the first attempt is retried
    as a whole transaction; the retry re-validates and returns a clean 409
    ``Conflict`` rather than a 500."""
    _seed_directory(dsql)
    dsql.seed_user_group("Connectivity PMs", admins=["pm-1"])
    dsql.inject_occ_conflict(attempt=1)
    result = _send(
        as_caller,
        ADMIN,
        "POST",
        GROUP_PATH,
        body={"name": "connectivity pms", "administrators": [{"id": "pm-2"}]},
        key="key-occ-1",
    )
    assert result["statusCode"] == 409
    assert _json(result)["reason"] == "Conflict"
    assert len(dsql.tables["identity_user_group"]) == 1
    assert dsql.tables["identity_user_group"][0]["name"] == "Connectivity PMs"
    assert _audit(dsql) == []


def test_occ_conflict_retry_succeeds_and_audits_once(
    moto_table: str, dsql: FakeDSQL, as_caller: Any
) -> None:
    """A retried whole transaction after one OCC conflict creates the group
    once and writes one audit row."""
    _seed_directory(dsql)
    dsql.inject_occ_conflict(attempt=1)
    result = _send(
        as_caller,
        ADMIN,
        "POST",
        GROUP_PATH,
        body={"name": "Connectivity PMs", "administrators": [{"id": "pm-1"}]},
        key="key-occ-ok-1",
    )
    assert result["statusCode"] == 201
    assert len(dsql.tables["identity_user_group"]) == 1
    assert [a["action"] for a in _audit(dsql)] == ["userGroup.create"]


def test_list_paging_validation_rejects_invalid_limit_and_offset_400(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """Schema-violating paging parameters are 400 ``InvalidInput``."""
    for query in ("limit=0", "limit=1001", "offset=-1", "offset=abc", "limit=abc"):
        result = _send(as_caller, ADMIN, "GET", GROUP_PATH, query_string=query)
        assert result["statusCode"] == 400
        assert _json(result)["reason"] == "InvalidInput"
    assert _audit(dsql) == []


def test_admin_reads_group_with_fields_selection_keeps_required_fields(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """``fields=`` selection keeps every required ``UserGroup`` property and
    drops non-selected optional attributes (TMF630)."""
    group_id = dsql.seed_user_group(
        "Connectivity PMs",
        admins=["pm-1"],
        members=["pm-2"],
        covered_customers=["customer-b"],
    )
    required = {
        "id",
        "href",
        "@type",
        "name",
        "administrators",
        "members",
        "coveredCustomers",
    }
    result = _send(
        as_caller,
        ADMIN,
        "GET",
        f"{GROUP_PATH}/{group_id}",
        query_string="fields=name",
    )
    assert result["statusCode"] == 200
    body = _json(result)
    assert set(body) == required
    assert body["name"] == "Connectivity PMs"
    assert [a["id"] for a in body["administrators"]] == ["pm-1"]

    listed = _send(as_caller, ADMIN, "GET", GROUP_PATH, query_string="fields=name")
    assert listed["statusCode"] == 200
    item = _json(listed)[0]
    assert set(item) == required


def test_command_without_idempotency_key_is_400_missing_key(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """A command submitted without ``Idempotency-Key`` is 400
    ``MissingIdempotencyKey`` with no change."""
    _seed_directory(dsql)
    result = _send(
        as_caller,
        ADMIN,
        "POST",
        GROUP_PATH,
        body={"name": "Connectivity PMs", "administrators": [{"id": "pm-1"}]},
    )
    assert result["statusCode"] == 400
    assert _json(result)["reason"] == "MissingIdempotencyKey"
    assert dsql.tables["identity_user_group"] == []


# ---------------------------------------------------------------------------
# Direct-operation checks (TmfApiError shape, same-transaction audit)
# ---------------------------------------------------------------------------


def test_create_direct_call_returns_tmf_response_with_location(
    dsql: FakeDSQL, vp: Any
) -> None:
    """The operation returns ``TmfResponse(201)`` with the Location header and
    writes the audit row in the same transaction (direct-call seam)."""
    _seed_directory(dsql)
    with use_caller(ADMIN):
        response = groups.create_user_group(
            parse_request(
                make_api_event(
                    method="POST",
                    path=GROUP_PATH,
                    body={
                        "name": "Connectivity PMs",
                        "administrators": [{"id": "pm-1"}],
                    },
                    headers={"Idempotency-Key": "direct-1"},
                )
            )
        )
    assert response.status == 201
    assert response.headers["Location"] == response.body["href"]  # type: ignore[index]
    assert _audit(dsql)[0]["action"] == "userGroup.create"


# ---------------------------------------------------------------------------
# Member display names on group reads (assign-projects-through-user-groups 3.2)
# ---------------------------------------------------------------------------


def test_group_read_shows_members_by_display_name(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """``GET /userGroup/{id}`` resolves member display names at read time: the
    trimmed recorded name precedes the email address, which precedes the
    identifier; the member's identifier stays beside the label and the whole
    member set costs one batched ``identity_user`` read (spec › A user group
    read shows its members by display name)."""
    dsql.seed_user("sub-pm-2", email="pm-2@example.internal")
    dsql.seed_user(
        "sub-pm-name", email="ignored@example.internal", display_name="  Ann  "
    )
    dsql.seed_user("sub-pm-noemail", email=None)
    dsql.seed_user("sub-pm-blank", email="blank@example.internal", display_name="   ")
    group_id = dsql.seed_user_group(
        "Connectivity PMs",
        admins=["admin-sub"],
        members=["sub-pm-2", "sub-pm-name", "sub-pm-noemail", "sub-pm-blank"],
    )
    result = _send(as_caller, ADMIN, "GET", f"{GROUP_PATH}/{group_id}")
    assert result["statusCode"] == 200
    body = _json(result)
    members = {member["user"]["id"]: member for member in body["members"]}
    assert members["sub-pm-2"]["displayName"] == "pm-2@example.internal"
    assert members["sub-pm-2"]["user"]["id"] == "sub-pm-2"
    assert members["sub-pm-name"]["displayName"] == "Ann"
    assert members["sub-pm-noemail"]["displayName"] == "sub-pm-noemail"
    assert members["sub-pm-blank"]["displayName"] == "blank@example.internal"
    assert all("roles" not in member for member in body["members"])
    assert all("customerAssignments" not in member for member in body["members"])

    executed = dsql.sql_for("AS display_name")
    assert len(executed) == 1
    sql, params = executed[0]
    assert "FROM identity_user u WHERE u.user_id = ANY(%s)" in sql
    assert set(params[0]) == {
        "sub-pm-2",
        "sub-pm-name",
        "sub-pm-noemail",
        "sub-pm-blank",
    }


def test_group_list_members_display_name_is_one_batched_query_per_page(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """``GET /userGroup`` resolves every member display name of a page in one
    batched ``identity_user`` query; a page with no members issues none."""
    dsql.seed_user("pm-1", email="pm-1@example.internal")
    dsql.seed_user("pm-2", email="pm-2@example.internal")
    dsql.seed_user("pm-3", email="pm-3@example.internal")
    dsql.seed_user_group("Alpha PMs", admins=["admin-sub"], members=["pm-1", "pm-2"])
    dsql.seed_user_group("Beta PMs", admins=["admin-sub"], members=["pm-3"])
    dsql.seed_user_group("Gamma PMs", admins=["admin-sub"])

    dsql.executed.clear()
    result = _send(as_caller, ADMIN, "GET", GROUP_PATH, query_string="limit=2")
    assert result["statusCode"] == 200
    items = _json(result)
    assert [item["name"] for item in items] == ["Alpha PMs", "Beta PMs"]
    labels = {
        member["user"]["id"]: member["displayName"]
        for item in items
        for member in item["members"]
    }
    assert labels == {
        "pm-1": "pm-1@example.internal",
        "pm-2": "pm-2@example.internal",
        "pm-3": "pm-3@example.internal",
    }
    executed = dsql.sql_for("AS display_name")
    assert len(executed) == 1
    assert set(executed[0][1][0]) == {"pm-1", "pm-2", "pm-3"}

    # A page with no members issues no directory query at all.
    dsql.executed.clear()
    second = _send(as_caller, ADMIN, "GET", GROUP_PATH, query_string="limit=1&offset=2")
    assert second["statusCode"] == 200
    assert _json(second)[0]["members"] == []
    assert dsql.sql_for("AS display_name") == []


def test_group_read_with_no_members_makes_no_directory_query(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """A group read with an empty member set performs zero directory reads."""
    group_id = dsql.seed_user_group("Connectivity PMs", admins=["pm-1"])
    dsql.executed.clear()
    result = _send(as_caller, ADMIN, "GET", f"{GROUP_PATH}/{group_id}")
    assert result["statusCode"] == 200
    assert _json(result)["members"] == []
    assert dsql.sql_for("AS display_name") == []


def test_group_read_directory_failure_is_503_service_unavailable(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """A directory failure while resolving member display names fails closed
    503 ``ServiceUnavailable`` on both the item and the collection read, with
    no group data disclosed."""
    dsql.seed_user("pm-2", email="pm-2@example.internal")
    group_id = dsql.seed_user_group(
        "Connectivity PMs", admins=["pm-1"], members=["pm-2"]
    )
    deps.set_provider(_FailingProvider(dsql, ("AS display_name",)))
    read = _send(as_caller, ADMIN, "GET", f"{GROUP_PATH}/{group_id}")
    assert read["statusCode"] == 503
    body = _json(read)
    assert body["code"] == "503"
    assert body["reason"] == "ServiceUnavailable"
    assert body["message"] == "The identity directory is unreachable"
    assert "members" not in body

    listed = _send(as_caller, ADMIN, "GET", GROUP_PATH)
    assert listed["statusCode"] == 503
    assert _json(listed)["reason"] == "ServiceUnavailable"
    assert "members" not in _json(listed)


def test_create_group_directory_failure_rolls_back_503(
    moto_table: str, dsql: FakeDSQL, as_caller: Any
) -> None:
    """A directory failure during a command's response label read fails closed
    503 ``ServiceUnavailable`` and rolls the whole write back (no group row,
    no child row, no audit row)."""
    dsql.seed_user("pm-1", email="pm-1@example.internal")
    dsql.seed_user("pm-2", email="pm-2@example.internal")
    deps.set_provider(_FailingProvider(dsql, ("AS display_name",)))
    result = _send(
        as_caller,
        ADMIN,
        "POST",
        GROUP_PATH,
        body={
            "name": "Connectivity PMs",
            "administrators": [{"id": "pm-1"}],
            "members": [{"id": "pm-2"}],
        },
        key="key-dir-fail-1",
    )
    assert result["statusCode"] == 503
    assert _json(result)["reason"] == "ServiceUnavailable"
    assert dsql.tables["identity_user_group"] == []
    assert dsql.tables["identity_user_group_admin"] == []
    assert dsql.tables["identity_user_group_member"] == []
    assert _audit(dsql) == []


# ---------------------------------------------------------------------------
# Group-deletion guard (assign-projects-through-user-groups 3.4)
# ---------------------------------------------------------------------------

_GUARD_PARAMETER_ENV = "GALAXY_PM_API_ENDPOINT_PARAMETER"
_GUARD_PARAMETER_NAME = "/galaxy/dev/project-management/api-endpoint"
_GUARD_API_ID = "a1b2c3d4e5"
_GUARD_VALID_BASE = f"https://{_GUARD_API_ID}.execute-api.us-east-2.amazonaws.com"
_GUARD_COLLECTION_PATH = "/tmf-api/projectManagement/v5/customerProject"
_GUARD_UNREACHABLE = (
    "The project-management service is unreachable; the user group was not deleted"
)
_GUARD_POLICY_CONFIGURATION_UNAVAILABLE = "The policy configuration is unavailable"


class _GuardResolver:
    """Records SSM parameter-name lookups; returns a scripted value or raises."""

    def __init__(
        self, value: Any = _GUARD_VALID_BASE, raises: BaseException | None = None
    ) -> None:
        self.value = value
        self.raises = raises
        self.calls: list[str] = []

    def __call__(self, parameter_name: str) -> Any:
        self.calls.append(parameter_name)
        if self.raises is not None:
            raise self.raises
        return self.value


class _GuardTransport:
    """Records the guard's outbound GET; returns a scripted response or raises."""

    def __init__(
        self, response: Any = None, raises: BaseException | None = None
    ) -> None:
        if response is not None:
            self.response = response
        else:
            self.response = pmc.HttpResponse(
                status=200, headers={"X-Total-Count": "0"}, body=b"[]"
            )
        self.raises = raises
        self.calls: list[dict[str, Any]] = []

    def get(self, *, url: str, headers: dict[str, str]) -> Any:
        self.calls.append({"url": url, "headers": dict(headers)})
        if self.raises is not None:
            raise self.raises
        return self.response


class _RecordingMetrics:
    """Records Powertools ``add_metric`` calls made by the handler module."""

    def __init__(self) -> None:
        self.records: list[tuple[str, str, float]] = []

    def add_metric(self, name: str, unit: str, value: float) -> None:
        self.records.append((name, unit, value))

    def count(self, name: str) -> float:
        return sum(value for metric, _unit, value in self.records if metric == name)


def _install_guard(
    *,
    response: Any = None,
    raises: BaseException | None = None,
    ssm_value: Any = _GUARD_VALID_BASE,
    ssm_raises: BaseException | None = None,
) -> tuple[_GuardResolver, _GuardTransport]:
    """Install a scripted guard client through the project-management seam."""
    resolver = _GuardResolver(ssm_value, ssm_raises)
    transport = _GuardTransport(response, raises)
    pmc.reset_endpoint_cache()
    pmc.set_client(
        pmc.ProjectManagementClient(
            parameter_resolver=resolver,
            transport=transport,
        )
    )
    return resolver, transport


def _guard_collection(items: list[dict[str, Any]], total: int | None = None) -> Any:
    """A 200 project-management collection response with ``X-Total-Count``."""
    count = len(items) if total is None else total
    return pmc.HttpResponse(
        status=200,
        headers={"X-Total-Count": str(count)},
        body=json.dumps(items).encode("utf-8"),
    )


@pytest.fixture(autouse=True)
def _healthy_guard(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The healthy guard default for the delivered group tests: a validated
    SSM base URL and a project-management double answering 200 with
    ``X-Total-Count: 0``."""
    monkeypatch.setenv(_GUARD_PARAMETER_ENV, _GUARD_PARAMETER_NAME)
    pmc.reset_endpoint_cache()
    pmc.set_client(
        pmc.ProjectManagementClient(
            parameter_resolver=_GuardResolver(),
            transport=_GuardTransport(),
        )
    )
    yield
    pmc.set_client(None)
    pmc.reset_endpoint_cache()


@pytest.fixture
def metrics(monkeypatch: pytest.MonkeyPatch) -> _RecordingMetrics:
    fake = _RecordingMetrics()
    monkeypatch.setattr(groups, "_metrics", fake, raising=False)
    return fake


def test_delete_group_owning_projects_is_409_group_owns_projects_nothing_deleted(
    moto_table: str,
    dsql: FakeDSQL,
    as_caller: Any,
    metrics: _RecordingMetrics,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Deleting a group that owns a project is refused 409 ``GroupOwnsProjects``
    with a TMF ``Error`` naming the project and the group; the group and all
    its child rows stay intact, no audit row is written, one warning log
    carries the group id, count and correlation id, and the
    ``group_deletion_blocked`` metric is emitted; the guard read forwards the
    caller's own bearer token, ``X-Correlation-Id`` and ``traceparent``."""
    _seed_directory(dsql)
    group_id = dsql.seed_user_group(
        "Connectivity PMs",
        admins=["pm-1"],
        members=["pm-2"],
        covered_customers=["customer-b"],
    )
    _resolver, transport = _install_guard(
        response=_guard_collection([{"id": "proj-1", "name": "Acme Phase 3"}], total=1)
    )
    traceparent = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    with caplog.at_level(logging.WARNING):
        result = _send(
            as_caller,
            ADMIN,
            "DELETE",
            f"{GROUP_PATH}/{group_id}",
            key="key-guard-409",
            headers={
                "X-Correlation-Id": "corr-guard-409",
                "traceparent": traceparent,
            },
        )
    assert result["statusCode"] == 409
    body = _json(result)
    assert body["code"] == "409"
    assert body["reason"] == "GroupOwnsProjects"
    assert body["status"] == "409"
    assert body["message"] == (
        "User group 'Connectivity PMs' owns projects: proj-1 (Acme Phase 3)"
    )
    assert result["headers"]["x-correlation-id"] == "corr-guard-409"

    # One forwarded-token guard read with the caller's own headers.
    assert len(transport.calls) == 1
    call = transport.calls[0]
    assert call["url"] == (
        f"{_GUARD_VALID_BASE}{_GUARD_COLLECTION_PATH}"
        f"?ownerGroupId={group_id}&fields=id,name&limit=10"
    )
    assert call["headers"]["Authorization"] == _DEFAULT_AUTHORIZATION
    assert call["headers"]["X-Correlation-Id"] == "corr-guard-409"
    assert call["headers"]["traceparent"] == traceparent

    # Nothing deleted: the group and every child row stay intact, no audit row.
    assert [row["name"] for row in dsql.tables["identity_user_group"]] == [
        "Connectivity PMs"
    ]
    assert [row["user_id"] for row in dsql.tables["identity_user_group_admin"]] == [
        "pm-1"
    ]
    assert [row["user_id"] for row in dsql.tables["identity_user_group_member"]] == [
        "pm-2"
    ]
    assert [
        row["customer_key"] for row in dsql.tables["identity_user_group_customer"]
    ] == ["customer-b"]
    assert _audit(dsql) == []

    # One warning log with group id, count and correlation id; block metric.
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    record = warnings[0]
    assert record.group_id == str(group_id)
    assert record.count == 1
    assert record.correlation_id == "corr-guard-409"
    assert _DEFAULT_TOKEN_VALUE not in caplog.text
    assert _DEFAULT_TOKEN_VALUE not in result["body"]
    assert metrics.count("group_deletion_blocked") == 1


def test_delete_group_after_reassignment_is_204_and_the_blocked_key_is_reusable(
    moto_table: str,
    dsql: FakeDSQL,
    as_caller: Any,
) -> None:
    """A blocked delete (409) does not consume its ``Idempotency-Key``: after
    the owning project is reassigned the guard reports an empty collection and
    the retry with the same key runs the delivered delete transaction (204)."""
    _seed_directory(dsql)
    group_id = dsql.seed_user_group(
        "Connectivity PMs",
        admins=["pm-1"],
        members=["pm-2"],
        covered_customers=["customer-b"],
    )
    _install_guard(
        response=_guard_collection([{"id": "proj-1", "name": "Acme Phase 3"}], total=1)
    )
    blocked = _send(
        as_caller,
        ADMIN,
        "DELETE",
        f"{GROUP_PATH}/{group_id}",
        key="key-guard-reassigned",
    )
    assert blocked["statusCode"] == 409
    assert len(dsql.tables["identity_user_group"]) == 1
    assert _audit(dsql) == []

    # The admin reassigns proj-1: the guard read now reports no owned project.
    _resolver, transport = _install_guard(response=_guard_collection([], total=0))
    deleted = _send(
        as_caller,
        ADMIN,
        "DELETE",
        f"{GROUP_PATH}/{group_id}",
        key="key-guard-reassigned",
    )
    assert deleted["statusCode"] == 204
    assert deleted["body"] == ""
    assert len(transport.calls) == 1
    assert dsql.tables["identity_user_group"] == []
    assert dsql.tables["identity_user_group_admin"] == []
    assert dsql.tables["identity_user_group_member"] == []
    assert dsql.tables["identity_user_group_customer"] == []
    audits = _audit(dsql)
    assert [a["action"] for a in audits] == ["userGroup.delete"]
    assert audits[0]["target"] == str(group_id)


def test_delete_group_owning_no_projects_runs_guard_then_delivered_204(
    moto_table: str,
    dsql: FakeDSQL,
    as_caller: Any,
) -> None:
    """A group that owns no project calls the guard once and then runs the
    delivered delete transaction: 204, children and group gone, one
    ``userGroup.delete`` audit row."""
    _seed_directory(dsql)
    group_id = dsql.seed_user_group(
        "Connectivity PMs",
        admins=["pm-1"],
        members=["pm-2"],
        covered_customers=["customer-b"],
    )
    _resolver, transport = _install_guard(response=_guard_collection([], total=0))
    result = _send(
        as_caller,
        ADMIN,
        "DELETE",
        f"{GROUP_PATH}/{group_id}",
        key="key-guard-empty-204",
        headers={"X-Correlation-Id": "corr-guard-empty-204"},
    )
    assert result["statusCode"] == 204
    assert result["body"] == ""
    assert len(transport.calls) == 1
    assert transport.calls[0]["url"] == (
        f"{_GUARD_VALID_BASE}{_GUARD_COLLECTION_PATH}"
        f"?ownerGroupId={group_id}&fields=id,name&limit=10"
    )
    assert transport.calls[0]["headers"]["Authorization"] == _DEFAULT_AUTHORIZATION
    assert transport.calls[0]["headers"]["X-Correlation-Id"] == "corr-guard-empty-204"
    assert dsql.tables["identity_user_group"] == []
    assert dsql.tables["identity_user_group_admin"] == []
    assert dsql.tables["identity_user_group_member"] == []
    assert dsql.tables["identity_user_group_customer"] == []
    audits = _audit(dsql)
    assert [a["action"] for a in audits] == ["userGroup.delete"]


@pytest.mark.parametrize(
    "guard_failure",
    [
        {"response": pmc.HttpResponse(status=500, headers={}, body=b"")},
        {"raises": TimeoutError()},
    ],
    ids=["upstream-500", "timeout"],
)
def test_delete_group_guard_unreachable_is_503_nothing_deleted_and_key_reusable(
    moto_table: str,
    dsql: FakeDSQL,
    as_caller: Any,
    guard_failure: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A project-management guard read that is unreachable fails closed 503
    ``ServiceUnavailable`` with the exact unreachable message, deletes nothing
    and writes no audit row; the idempotency key is not consumed, so a retry
    after recovery deletes the group with the same key."""
    _seed_directory(dsql)
    group_id = dsql.seed_user_group(
        "Connectivity PMs",
        admins=["pm-1"],
        members=["pm-2"],
        covered_customers=["customer-b"],
    )
    _install_guard(**guard_failure)
    with caplog.at_level(logging.WARNING):
        failed = _send(
            as_caller,
            ADMIN,
            "DELETE",
            f"{GROUP_PATH}/{group_id}",
            key="key-guard-503",
            headers={"X-Correlation-Id": "corr-guard-503"},
        )
    assert failed["statusCode"] == 503
    body = _json(failed)
    assert body["code"] == "503"
    assert body["reason"] == "ServiceUnavailable"
    assert body["status"] == "503"
    assert body["message"] == _GUARD_UNREACHABLE
    assert failed["headers"]["x-correlation-id"] == "corr-guard-503"
    assert _DEFAULT_TOKEN_VALUE not in caplog.text
    assert _DEFAULT_TOKEN_VALUE not in failed["body"]
    assert [row["name"] for row in dsql.tables["identity_user_group"]] == [
        "Connectivity PMs"
    ]
    assert [row["user_id"] for row in dsql.tables["identity_user_group_admin"]] == [
        "pm-1"
    ]
    assert [row["user_id"] for row in dsql.tables["identity_user_group_member"]] == [
        "pm-2"
    ]
    assert [
        row["customer_key"] for row in dsql.tables["identity_user_group_customer"]
    ] == ["customer-b"]
    assert _audit(dsql) == []

    # Recovery: the failed command did not consume its key.
    _install_guard(response=_guard_collection([], total=0))
    retried = _send(
        as_caller,
        ADMIN,
        "DELETE",
        f"{GROUP_PATH}/{group_id}",
        key="key-guard-503",
        headers={"X-Correlation-Id": "corr-guard-503-retry"},
    )
    assert retried["statusCode"] == 204
    assert dsql.tables["identity_user_group"] == []
    assert [a["action"] for a in _audit(dsql)] == ["userGroup.delete"]


def test_delete_group_guard_malformed_ssm_value_is_503_no_request_no_token(
    moto_table: str,
    dsql: FakeDSQL,
    as_caller: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A malformed SSM base URL is refused 503 ``The policy configuration is
    unavailable`` before any request: the SSM value is read but no token is
    sent, nothing is deleted, no audit row is written and the value is not
    logged."""
    _seed_directory(dsql)
    group_id = dsql.seed_user_group(
        "Connectivity PMs",
        admins=["pm-1"],
        members=["pm-2"],
        covered_customers=["customer-b"],
    )
    resolver, transport = _install_guard(ssm_value="https://evil.example")
    with caplog.at_level(logging.ERROR):
        result = _send(
            as_caller,
            ADMIN,
            "DELETE",
            f"{GROUP_PATH}/{group_id}",
            key="key-guard-ssm",
            headers={"X-Correlation-Id": "corr-guard-ssm"},
        )
    assert result["statusCode"] == 503
    body = _json(result)
    assert body["code"] == "503"
    assert body["reason"] == "ServiceUnavailable"
    assert body["message"] == _GUARD_POLICY_CONFIGURATION_UNAVAILABLE
    assert resolver.calls == [_GUARD_PARAMETER_NAME]
    assert transport.calls == []
    assert _DEFAULT_TOKEN_VALUE not in caplog.text
    assert "evil.example" not in caplog.text
    assert _DEFAULT_TOKEN_VALUE not in result["body"]
    assert len(dsql.tables["identity_user_group"]) == 1
    assert _audit(dsql) == []


def test_delete_group_guard_missing_env_var_is_503_without_ssm_read_or_request(
    moto_table: str,
    dsql: FakeDSQL,
    as_caller: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing ``GALAXY_PM_API_ENDPOINT_PARAMETER`` fails closed 503 ``The
    policy configuration is unavailable`` with no SSM read, no request and no
    token sent; nothing is deleted."""
    _seed_directory(dsql)
    group_id = dsql.seed_user_group("Connectivity PMs", admins=["pm-1"])
    monkeypatch.delenv(_GUARD_PARAMETER_ENV, raising=False)
    resolver, transport = _install_guard()
    result = _send(
        as_caller,
        ADMIN,
        "DELETE",
        f"{GROUP_PATH}/{group_id}",
        key="key-guard-env",
    )
    assert result["statusCode"] == 503
    assert _json(result)["reason"] == "ServiceUnavailable"
    assert _json(result)["message"] == _GUARD_POLICY_CONFIGURATION_UNAVAILABLE
    assert resolver.calls == []
    assert transport.calls == []
    assert len(dsql.tables["identity_user_group"]) == 1
    assert _audit(dsql) == []


@pytest.mark.parametrize(
    "caller",
    [GROUP_ADMIN, USER],
    ids=["group-admin", "no-authority"],
)
def test_delete_group_non_admin_is_403_before_any_guard_call(
    moto_table: str,
    dsql: FakeDSQL,
    as_caller: Any,
    caller: Caller,
) -> None:
    """A non-admin is refused 403 before any guard call: no SSM read, no guard
    request, no token sent, group intact and a ``request.denied`` audit row."""
    _seed_directory(dsql)
    group_id = dsql.seed_user_group(
        "Connectivity PMs",
        admins=[GROUP_ADMIN.subject],
        members=["pm-2"],
        covered_customers=["customer-b"],
    )
    resolver, transport = _install_guard()
    result = _send(
        as_caller,
        caller,
        "DELETE",
        f"{GROUP_PATH}/{group_id}",
        key="key-guard-403",
    )
    assert result["statusCode"] == 403
    assert _json(result)["reason"] == "Forbidden"
    assert resolver.calls == []
    assert transport.calls == []
    assert len(dsql.tables["identity_user_group"]) == 1
    audits = _audit(dsql)
    assert [a["action"] for a in audits] == ["request.denied"]
    assert audits[0]["outcome"] == "denied"


def test_delete_group_admin_unknown_group_is_404_before_any_guard_call(
    moto_table: str,
    dsql: FakeDSQL,
    as_caller: Any,
) -> None:
    """An admin deleting an unknown or malformed group id gets 404 before the
    guard: no SSM read, no guard request and no audit row."""
    resolver, transport = _install_guard()
    unknown = uuid.uuid4()
    for index, path in enumerate(
        (f"{GROUP_PATH}/{unknown}", f"{GROUP_PATH}/not-a-uuid")
    ):
        result = _send(as_caller, ADMIN, "DELETE", path, key=f"key-guard-404-{index}")
        assert result["statusCode"] == 404
        assert _json(result)["reason"] == "NotFound"
    assert resolver.calls == []
    assert transport.calls == []
    assert _audit(dsql) == []


def test_delete_group_blocked_message_bounds_names_and_reports_remaining(
    moto_table: str,
    dsql: FakeDSQL,
    as_caller: Any,
    metrics: _RecordingMetrics,
) -> None:
    """The 409 message lists at most the returned projects with names truncated
    to 120 characters and ``N = total − listed`` from ``X-Total-Count``."""
    _seed_directory(dsql)
    group_id = dsql.seed_user_group("Connectivity PMs", admins=["pm-1"])
    long_name = "A" * 200
    _install_guard(
        response=_guard_collection(
            [
                {"id": "proj-1", "name": long_name},
                {"id": "proj-2", "name": "Beta"},
            ],
            total=12,
        )
    )
    result = _send(
        as_caller,
        ADMIN,
        "DELETE",
        f"{GROUP_PATH}/{group_id}",
        key="key-guard-bound",
    )
    assert result["statusCode"] == 409
    message = _json(result)["message"]
    assert message == (
        f"User group 'Connectivity PMs' owns projects: "
        f"proj-1 ({'A' * 120}), proj-2 (Beta), and 10 more"
    )
    assert "A" * 121 not in message
    assert metrics.count("group_deletion_blocked") == 1
