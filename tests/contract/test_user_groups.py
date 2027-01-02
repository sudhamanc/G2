"""Contract tests: userGroup / userGroupMember / userGroupAuthority and the
``userGroup`` contract shapes (add-user-groups task 8.2).

Explicit WSGI-harness suite over the real ``identity_access.router.handler``
(``tests/contract/identity_wsgi.py``) exercising contracts/openapi/
identity-access.yaml 1.3.0: status codes, ``Location``/204, TMF630 paging
headers and ``fields=``, merge-patch semantics, ``Idempotency-Key`` required
and replay, the TMF ``Error`` shape for 400/401/403/404/409/503/500, and the
authority probe shapes for admin / group admin / caller with neither / Client
/ policy outage.

The harness policy fake evaluates the five additive Cedar actions
store-independently (admin allow; group admin only when the administered set
contains the target group or is non-empty for the collection/search; caller
with neither authority denied; Client denied), so the harness runs the same
allow/deny decisions the deployed permits make.

Run::

    uv run --with schemathesis pytest tests/contract/test_user_groups.py -q
"""

from __future__ import annotations

import logging
import uuid

import pytest
from identity_wsgi import (
    ADMIN_CALLER,
    GROUP_ADMIN_CALLER,
    M2M_CLIENT_CALLER,
    PLAIN_USER_CALLER,
    PM_GUARD_COLLECTION_PATH,
    PM_GUARD_MALFORMED_VALUES,
    PM_GUARD_PARAMETER_NAME,
    PM_GUARD_POLICY_CONFIGURATION_MESSAGE,
    PM_GUARD_UNREACHABLE_MESSAGE,
    PM_GUARD_VALID_BASE,
    call,
    caller_injection,
    dsql,
    pm_guard_parameter_calls,
    pm_guard_requests,
    policy_calls,
    reset_harness,
    seed_group,
    set_caller,
    set_pm_endpoint_parameter,
    set_pm_endpoint_parameter_error,
    set_pm_guard_body,
    set_pm_guard_empty,
    set_pm_guard_malformed_body,
    set_pm_guard_projects,
    set_pm_guard_raises,
    set_pm_guard_redirect,
    set_pm_guard_status,
    set_pm_guard_timeout,
    set_policy,
    table_rows,
    unset_pm_endpoint_parameter_env,
)

BASE = "/tmf-api/identityAccessManagement/v1"
GROUPS = f"{BASE}/userGroup"
MEMBERS = f"{BASE}/userGroupMember"
AUTHORITY = f"{BASE}/userGroupAuthority"
USERS = f"{BASE}/user"
UNKNOWN_UUID = "00000000-0000-4000-8000-000000000099"
IDEMPOTENCY_TABLE = "galaxy-idempotency-contract"


def _clear_idempotency_table() -> None:
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    desc = client.describe_table(TableName=IDEMPOTENCY_TABLE)["Table"]
    key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
    start_key: dict | None = None
    while True:
        resp = client.scan(
            TableName=IDEMPOTENCY_TABLE,
            **({"ExclusiveStartKey": start_key} if start_key else {}),
        )
        for item in resp.get("Items", []):
            client.delete_item(TableName=IDEMPOTENCY_TABLE, Key={a: item[a] for a in key_attrs})
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            break


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_table() -> object:
    import boto3
    from moto import mock_aws

    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=IDEMPOTENCY_TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield


@pytest.fixture(autouse=True)
def _fresh_state() -> object:
    reset_harness()
    _clear_idempotency_table()
    with caller_injection():
        yield


def _assert_tmf_error(result: object, status: int) -> None:
    assert result.status == status, f"expected {status}, got {result.status}: {result.body}"
    assert isinstance(result.body, dict)
    assert result.body.get("code"), "TMF Error.code must be non-empty"
    assert result.body.get("reason"), "TMF Error.reason must be non-empty"
    assert "data" not in result.body
    assert result.headers.get("x-correlation-id")


def _seed_admin_group(name: str = "Connectivity PMs", **kwargs: object) -> uuid.UUID:
    """Seed a group administered by GROUP_ADMIN_CALLER (no admin role)."""
    return seed_group(
        name,
        admins=list(kwargs.get("admins", ["group-admin-contract-sub"])),
        members=list(kwargs.get("members", ())),
        covered_customers=list(kwargs.get("covered_customers", ())),
    )


# ---------------------------------------------------------------------------
# userGroup: admin CRUD
# ---------------------------------------------------------------------------


def test_admin_creates_user_group() -> None:
    """Spec: 'Admin creates a user group' — 201 + Location; read-back shows
    name, admins, zero members and covered customer."""
    created = call(
        "POST",
        GROUPS,
        headers={"Idempotency-Key": "key-group-create-1"},
        json_body={
            "name": "Connectivity PMs",
            "administrators": [{"id": "pm-contract-sub"}],
            "coveredCustomers": [{"id": "customer-b"}],
        },
    )
    assert created.status == 201, created.body
    assert created.body["@type"] == "UserGroup"
    assert created.body["id"]
    assert created.body["href"].startswith(f"{GROUPS}/")
    assert created.headers["location"] == created.body["href"]
    group_id = created.body["id"]

    fetched = call("GET", f"{GROUPS}/{group_id}")
    assert fetched.status == 200, fetched.body
    assert fetched.body["name"] == "Connectivity PMs"
    assert [ref["id"] for ref in fetched.body["administrators"]] == ["pm-contract-sub"]
    assert fetched.body["members"] == []
    assert [ref["id"] for ref in fetched.body["coveredCustomers"]] == ["customer-b"]
    assert fetched.body["createdAt"]
    assert fetched.body["updatedAt"]

    audits = [
        row
        for row in table_rows("identity_audit_entry")
        if row.get("action") == "userGroup.create"
    ]
    assert len(audits) == 1
    assert audits[0]["target"] == group_id
    assert audits[0]["outcome"] == "success"


def test_admin_renames_group_and_changes_admins_and_customers() -> None:
    """Spec: 'Admin renames a group and changes its admins and customers'."""
    group_id = _seed_admin_group(
        "Old Name",
        admins=["group-admin-contract-sub"],
        covered_customers=["customer-a"],
    )
    patched = call(
        "PATCH",
        f"{GROUPS}/{group_id}",
        headers={
            "Idempotency-Key": "key-group-patch-rename",
            "Content-Type": "application/merge-patch+json",
        },
        json_body={
            "name": "Connectivity PMs EU",
            "administrators": [{"id": "group-admin-contract-sub"}, {"id": "pm-contract-sub"}],
            "coveredCustomers": [{"id": "customer-a"}, {"id": "customer-b"}],
        },
        content_type="application/merge-patch+json",
    )
    assert patched.status == 200, patched.body
    assert patched.body["name"] == "Connectivity PMs EU"
    assert [ref["id"] for ref in patched.body["administrators"]] == [
        "group-admin-contract-sub",
        "pm-contract-sub",
    ]
    assert [ref["id"] for ref in patched.body["coveredCustomers"]] == [
        "customer-a",
        "customer-b",
    ]

    read_back = call("GET", f"{GROUPS}/{group_id}")
    assert read_back.status == 200
    assert read_back.body["name"] == "Connectivity PMs EU"


def test_admin_deletes_user_group() -> None:
    """Spec: 'Admin deletes a user group' — 204, no body; absent from list;
    direct read 404."""
    member_id = call("GET", "/userGroup")
    del member_id  # keep the read line explicit
    group_id = seed_group(
        "Connectivity PMs",
        admins=["group-admin-contract-sub"],
        members=["pm-two-contract-sub"],
        covered_customers=["customer-b"],
    )
    deleted = call(
        "DELETE",
        f"{GROUPS}/{group_id}",
        headers={"Idempotency-Key": "key-group-delete-1"},
    )
    assert deleted.status == 204
    assert deleted.body is None

    listed = call("GET", GROUPS)
    assert listed.status == 200
    assert listed.body == []
    gone = call("GET", f"{GROUPS}/{group_id}")
    _assert_tmf_error(gone, 404)
    assert table_rows("identity_user_group") == []
    assert table_rows("identity_user_group_admin") == []
    assert table_rows("identity_user_group_member") == []
    assert table_rows("identity_user_group_customer") == []


def test_group_collection_pages_with_tmf630_headers() -> None:
    """Spec: 'Group collection pages with TMF630 headers' — limit=2 with
    X-Total-Count 3 / X-Result-Count 2; fields= selection drops unselected
    optional fields."""
    for name in ("Alpha PMs", "Beta PMs", "Gamma PMs"):
        _seed_admin_group(name, admins=["pm-contract-sub"])
    listed = call("GET", f"{GROUPS}?limit=2")
    assert listed.status == 200, listed.body
    assert listed.headers["x-total-count"] == "3"
    assert listed.headers["x-result-count"] == "2"
    assert len(listed.body) == 2
    assert [item["name"] for item in listed.body] == ["Alpha PMs", "Beta PMs"]

    selected = call("GET", f"{GROUPS}?fields=name")
    assert selected.status == 200
    assert all("createdAt" not in item for item in selected.body)
    assert all("name" in item for item in selected.body)


def test_duplicate_group_creation_is_idempotent() -> None:
    """Spec: 'Duplicate group creation is idempotent' — same key returns the
    identical status/body and creates exactly one group."""
    body = {
        "name": "Connectivity PMs",
        "administrators": [{"id": "pm-contract-sub"}],
    }
    first = call("POST", GROUPS, headers={"Idempotency-Key": "key-group-1"}, json_body=body)
    assert first.status == 201, first.body
    replay = call(
        "POST",
        GROUPS,
        headers={"Idempotency-Key": "key-group-1", "X-Correlation-Id": "corr-replay-1"},
        json_body=body,
    )
    assert replay.status == 201
    assert replay.body == first.body
    assert replay.headers["location"] == first.headers["location"]
    assert replay.headers["x-correlation-id"] == "corr-replay-1"
    assert len(table_rows("identity_user_group")) == 1


def test_invalid_group_payload_is_refused() -> None:
    """Spec: 'Invalid group payload is refused' — no admin, empty name, unknown
    user as admin, unknown customer, malformed body → 400; duplicate existing
    name → 409; no group created."""
    bad_payloads = [
        {"name": "No Admins", "administrators": []},
        {"name": "", "administrators": [{"id": "pm-contract-sub"}]},
        {
            "name": "Unknown User",
            "administrators": [{"id": "no-such-user"}],
        },
        {
            "name": "Unknown Customer",
            "administrators": [{"id": "pm-contract-sub"}],
            "coveredCustomers": [{"id": "no-such-customer"}],
        },
        {"name": 123, "administrators": [{"id": "pm-contract-sub"}]},
        {"administrators": [{"id": "pm-contract-sub"}]},
        {"name": "Disabled Admin", "administrators": [{"id": "disabled-contract-sub"}]},
    ]
    for index, payload in enumerate(bad_payloads):
        result = call(
            "POST",
            GROUPS,
            headers={"Idempotency-Key": f"key-group-invalid-{index}"},
            json_body=payload,
        )
        _assert_tmf_error(result, 400)
        assert result.body["reason"] == "InvalidInput"
    assert table_rows("identity_user_group") == []

    # Create once then attempt a case/whitespace-duplicate name → 409.
    first = call(
        "POST",
        GROUPS,
        headers={"Idempotency-Key": "key-group-dup-source"},
        json_body={
            "name": "Connectivity PMs",
            "administrators": [{"id": "pm-contract-sub"}],
        },
    )
    assert first.status == 201, first.body
    duplicate = call(
        "POST",
        GROUPS,
        headers={"Idempotency-Key": "key-group-dup-target"},
        json_body={
            "name": "  connectivity pms ",
            "administrators": [{"id": "pm-contract-sub"}],
        },
    )
    _assert_tmf_error(duplicate, 409)
    assert duplicate.body["reason"] == "Conflict"
    assert len(table_rows("identity_user_group")) == 1


def test_non_admin_cannot_manage_groups() -> None:
    """Spec: 'Non-admin cannot manage groups' — create, rename, delete, admins
    and customers are refused 403 with no change."""
    group_id = _seed_admin_group("Connectivity PMs", admins=["pm-contract-sub"])
    set_caller(GROUP_ADMIN_CALLER)

    create = call(
        "POST",
        GROUPS,
        headers={"Idempotency-Key": "key-group-nonadmin-create"},
        json_body={
            "name": "Another Group",
            "administrators": [{"id": "pm-contract-sub"}],
        },
    )
    _assert_tmf_error(create, 403)
    rename = call(
        "PATCH",
        f"{GROUPS}/{group_id}",
        headers={"Idempotency-Key": "key-group-nonadmin-rename"},
        json_body={"name": "Renamed"},
    )
    _assert_tmf_error(rename, 403)
    admins = call(
        "PATCH",
        f"{GROUPS}/{group_id}",
        headers={"Idempotency-Key": "key-group-nonadmin-admins"},
        json_body={"administrators": [{"id": "pm-contract-sub"}]},
    )
    _assert_tmf_error(admins, 403)
    customers = call(
        "PATCH",
        f"{GROUPS}/{group_id}",
        headers={"Idempotency-Key": "key-group-nonadmin-customers"},
        json_body={"coveredCustomers": [{"id": "customer-b"}]},
    )
    _assert_tmf_error(customers, 403)
    delete = call(
        "DELETE",
        f"{GROUPS}/{group_id}",
        headers={"Idempotency-Key": "key-group-nonadmin-delete"},
    )
    _assert_tmf_error(delete, 403)

    assert len(table_rows("identity_user_group")) == 1
    assert [
        row["name"] for row in table_rows("identity_user_group")
    ] == ["Connectivity PMs"]
    assert table_rows("identity_user_group_customer") == []
    denied = [
        row
        for row in table_rows("identity_audit_entry")
        if row.get("action") == "request.denied"
    ]
    assert len(denied) == 5
    assert all(row["outcome"] == "denied" for row in denied)


def test_get_user_group_by_id_statuses() -> None:
    """Spec: admin read 200 / 404 (unknown and malformed id); group admin reads
    own group 200 and is refused 403 on another group; caller with neither
    authority 403 with no data."""
    own = _seed_admin_group("Own Group", admins=["group-admin-contract-sub"])
    other = _seed_admin_group("Other Group", admins=["pm-contract-sub"])

    admin_ok = call("GET", f"{GROUPS}/{own}")
    assert admin_ok.status == 200, admin_ok.body
    unknown = call("GET", f"{GROUPS}/{UNKNOWN_UUID}")
    _assert_tmf_error(unknown, 404)
    malformed = call("GET", f"{GROUPS}/not-a-uuid")
    _assert_tmf_error(malformed, 404)

    set_caller(GROUP_ADMIN_CALLER)
    own_read = call("GET", f"{GROUPS}/{own}")
    assert own_read.status == 200, own_read.body
    assert own_read.body["name"] == "Own Group"
    other_read = call("GET", f"{GROUPS}/{other}")
    _assert_tmf_error(other_read, 403)
    assert "Other Group" not in str(other_read.body)
    unknown_as_group_admin = call("GET", f"{GROUPS}/{UNKNOWN_UUID}")
    _assert_tmf_error(unknown_as_group_admin, 403)

    set_caller(PLAIN_USER_CALLER)
    neither = call("GET", f"{GROUPS}/{own}")
    _assert_tmf_error(neither, 403)


def test_patch_user_group_merge_patch_semantics() -> None:
    """Merge patch: absent field unchanged; present array replaces the set;
    [] clears members/customers; null → 400; administrators: [] → 409."""
    group_id = seed_group(
        "Connectivity PMs",
        admins=["pm-contract-sub"],
        members=["pm-two-contract-sub"],
        covered_customers=["customer-a", "customer-b"],
    )

    # Absent fields stay unchanged.
    rename_only = call(
        "PATCH",
        f"{GROUPS}/{group_id}",
        headers={"Idempotency-Key": "key-patch-absent"},
        json_body={"name": "Connectivity PMs EU"},
    )
    assert rename_only.status == 200, rename_only.body
    assert rename_only.body["name"] == "Connectivity PMs EU"
    assert [ref["id"] for ref in rename_only.body["administrators"]] == ["pm-contract-sub"]
    assert [ref["user"]["id"] for ref in rename_only.body["members"]] == [
        "pm-two-contract-sub"
    ]
    assert [ref["id"] for ref in rename_only.body["coveredCustomers"]] == [
        "customer-a",
        "customer-b",
    ]

    # Present arrays replace the set; [] clears members / customers.
    cleared = call(
        "PATCH",
        f"{GROUPS}/{group_id}",
        headers={"Idempotency-Key": "key-patch-clear"},
        json_body={"members": [], "coveredCustomers": []},
    )
    assert cleared.status == 200, cleared.body
    assert cleared.body["members"] == []
    assert cleared.body["coveredCustomers"] == []
    assert [ref["id"] for ref in cleared.body["administrators"]] == ["pm-contract-sub"]

    # null in a merge patch → 400.
    for index, payload in enumerate(
        [{"name": None}, {"members": None}, {"administrators": None}]
    ):
        null_result = call(
            "PATCH",
            f"{GROUPS}/{group_id}",
            headers={"Idempotency-Key": f"key-patch-null-{index}"},
            json_body=payload,
        )
        _assert_tmf_error(null_result, 400)
        assert null_result.body["reason"] == "InvalidInput"

    # administrators: [] → 409 last-admin invariant, no change.
    empty_admins = call(
        "PATCH",
        f"{GROUPS}/{group_id}",
        headers={"Idempotency-Key": "key-patch-empty-admins"},
        json_body={"administrators": []},
    )
    _assert_tmf_error(empty_admins, 409)
    assert empty_admins.body["reason"] == "Conflict"
    assert len(table_rows("identity_user_group_admin")) == 1

    # Unknown user/customer in a patch → 400, no change.
    unknown_user = call(
        "PATCH",
        f"{GROUPS}/{group_id}",
        headers={"Idempotency-Key": "key-patch-unknown-user"},
        json_body={"administrators": [{"id": "ghost-user"}]},
    )
    _assert_tmf_error(unknown_user, 400)
    assert len(table_rows("identity_user_group_admin")) == 1


def test_delete_user_group_unknown_is_404() -> None:
    unknown = call(
        "DELETE",
        f"{GROUPS}/{UNKNOWN_UUID}",
        headers={"Idempotency-Key": "key-delete-unknown"},
    )
    _assert_tmf_error(unknown, 404)
    malformed = call(
        "DELETE",
        f"{GROUPS}/not-a-uuid",
        headers={"Idempotency-Key": "key-delete-malformed"},
    )
    _assert_tmf_error(malformed, 404)


# ---------------------------------------------------------------------------
# userGroupMember: add / remove
# ---------------------------------------------------------------------------


def test_group_admin_adds_and_removes_member() -> None:
    """Spec: 'Group admin adds an existing user as a member' and 'Group admin
    removes a member' — 201 + Location, read-back lists the member; 204."""
    group_id = seed_group(
        "Connectivity PMs",
        admins=["group-admin-contract-sub"],
        covered_customers=["customer-b"],
    )
    set_caller(GROUP_ADMIN_CALLER)

    added = call(
        "POST",
        MEMBERS,
        headers={"Idempotency-Key": "key-member-add-1"},
        json_body={
            "group": {"id": str(group_id)},
            "user": {"id": "pm-two-contract-sub"},
        },
    )
    assert added.status == 201, added.body
    assert added.body["@type"] == "UserGroupMember"
    assert added.body["group"]["id"] == str(group_id)
    assert added.body["user"]["id"] == "pm-two-contract-sub"
    assert added.body["href"].startswith(f"{MEMBERS}/")
    assert added.headers["location"] == added.body["href"]
    member_id = added.body["id"]

    fetched = call("GET", f"{GROUPS}/{group_id}")
    assert fetched.status == 200
    assert [ref["user"]["id"] for ref in fetched.body["members"]] == [
        "pm-two-contract-sub"
    ]
    assert fetched.body["members"][0]["id"] == member_id

    removed = call(
        "DELETE",
        f"{MEMBERS}/{member_id}",
        headers={"Idempotency-Key": "key-member-remove-1"},
    )
    assert removed.status == 204
    assert removed.body is None
    fetched_after = call("GET", f"{GROUPS}/{group_id}")
    assert fetched_after.body["members"] == []


def test_group_member_create_errors() -> None:
    """POST /userGroupMember: missing key → 400 MissingIdempotencyKey; unknown
    or malformed group / unknown user → 400/404; duplicate → 409; non-admin on
    an unknown or other group → 403; Client → 403."""
    group_id = seed_group(
        "Connectivity PMs",
        admins=["group-admin-contract-sub"],
        members=["pm-two-contract-sub"],
    )
    body = {"group": {"id": str(group_id)}, "user": {"id": "pm-contract-sub"}}

    missing_key = call("POST", MEMBERS, json_body=body)
    _assert_tmf_error(missing_key, 400)
    assert missing_key.body["reason"] == "MissingIdempotencyKey"

    # Admin: unknown group uuid → 404; malformed group id → 400; unknown user → 400.
    unknown_group = call(
        "POST",
        MEMBERS,
        headers={"Idempotency-Key": "key-member-unknown-group"},
        json_body={"group": {"id": UNKNOWN_UUID}, "user": {"id": "pm-contract-sub"}},
    )
    _assert_tmf_error(unknown_group, 404)
    malformed_group = call(
        "POST",
        MEMBERS,
        headers={"Idempotency-Key": "key-member-malformed-group"},
        json_body={"group": {"id": "not-a-uuid"}, "user": {"id": "pm-contract-sub"}},
    )
    _assert_tmf_error(malformed_group, 400)
    assert malformed_group.body["reason"] == "InvalidInput"
    unknown_user = call(
        "POST",
        MEMBERS,
        headers={"Idempotency-Key": "key-member-unknown-user"},
        json_body={"group": {"id": str(group_id)}, "user": {"id": "ghost"}},
    )
    _assert_tmf_error(unknown_user, 400)

    # Duplicate with a new key → 409.
    duplicate = call(
        "POST",
        MEMBERS,
        headers={"Idempotency-Key": "key-member-duplicate"},
        json_body={
            "group": {"id": str(group_id)},
            "user": {"id": "pm-two-contract-sub"},
        },
    )
    _assert_tmf_error(duplicate, 409)
    assert duplicate.body["reason"] == "Conflict"

    # Group admin on an unknown or another group → 403 before any load.
    other = seed_group("Other Group", admins=["pm-contract-sub"])
    set_caller(GROUP_ADMIN_CALLER)
    other_result = call(
        "POST",
        MEMBERS,
        headers={"Idempotency-Key": "key-member-other-group"},
        json_body={"group": {"id": str(other)}, "user": {"id": "pm-contract-sub"}},
    )
    _assert_tmf_error(other_result, 403)
    unknown_result = call(
        "POST",
        MEMBERS,
        headers={"Idempotency-Key": "key-member-unknown-as-group-admin"},
        json_body={"group": {"id": UNKNOWN_UUID}, "user": {"id": "pm-contract-sub"}},
    )
    _assert_tmf_error(unknown_result, 403)
    malformed_body = call(
        "POST",
        MEMBERS,
        headers={"Idempotency-Key": "key-member-malformed-body"},
        json_body={"user": {"id": "pm-contract-sub"}},
    )
    _assert_tmf_error(malformed_body, 403)
    assert len(table_rows("identity_user_group_member")) == 1

    # Client → 403.
    set_caller(M2M_CLIENT_CALLER)
    client = call("POST", MEMBERS, headers={"Idempotency-Key": "key-member-client"}, json_body=body)
    _assert_tmf_error(client, 403)


def test_duplicate_member_addition_is_idempotent() -> None:
    """Spec: 'Duplicate member addition is idempotent' — same key replays the
    201 body and Location, exactly one membership row."""
    group_id = seed_group("Connectivity PMs", admins=["group-admin-contract-sub"])
    set_caller(GROUP_ADMIN_CALLER)
    body = {
        "group": {"id": str(group_id)},
        "user": {"id": "pm-two-contract-sub"},
    }
    first = call(
        "POST", MEMBERS, headers={"Idempotency-Key": "key-member-1"}, json_body=body
    )
    assert first.status == 201, first.body
    replay = call(
        "POST",
        MEMBERS,
        headers={"Idempotency-Key": "key-member-1", "X-Correlation-Id": "corr-replay-2"},
        json_body=body,
    )
    assert replay.status == 201
    assert replay.body == first.body
    assert replay.headers["location"] == first.headers["location"]
    assert replay.headers["x-correlation-id"] == "corr-replay-2"
    assert len(table_rows("identity_user_group_member")) == 1


def test_group_member_delete_errors() -> None:
    """DELETE /userGroupMember/{id}: admin unknown/malformed → 404; group admin
    unknown or another group's member → identical 403 (no existence oracle);
    non-member admin removal → 404."""
    seed_group(
        "Connectivity PMs",
        admins=["group-admin-contract-sub"],
        members=["pm-two-contract-sub"],
    )
    other_group = seed_group(
        "Other Group", admins=["pm-contract-sub"], members=["pm-contract-sub"]
    )
    member_id = table_rows("identity_user_group_member")[0]["id"]
    other_member_id = next(
        row["id"]
        for row in table_rows("identity_user_group_member")
        if str(row["group_id"]) == str(other_group)
    )

    # Admin: unknown and malformed ids → 404.
    unknown_admin = call(
        "DELETE",
        f"{MEMBERS}/{UNKNOWN_UUID}",
        headers={"Idempotency-Key": "key-del-unknown-admin"},
    )
    _assert_tmf_error(unknown_admin, 404)
    malformed_admin = call(
        "DELETE",
        f"{MEMBERS}/not-a-uuid",
        headers={"Idempotency-Key": "key-del-malformed-admin"},
    )
    _assert_tmf_error(malformed_admin, 404)

    # Group admin: another group's member and an unknown member → 403.
    set_caller(GROUP_ADMIN_CALLER)
    other_attempt = call(
        "DELETE",
        f"{MEMBERS}/{other_member_id}",
        headers={"Idempotency-Key": "key-del-other-group"},
    )
    _assert_tmf_error(other_attempt, 403)
    unknown_attempt = call(
        "DELETE",
        f"{MEMBERS}/{UNKNOWN_UUID}",
        headers={"Idempotency-Key": "key-del-unknown-group-admin"},
    )
    _assert_tmf_error(unknown_attempt, 403)
    assert len(table_rows("identity_user_group_member")) == 2

    # Caller with neither authority → 403.
    set_caller(PLAIN_USER_CALLER)
    neither = call(
        "DELETE",
        f"{MEMBERS}/{member_id}",
        headers={"Idempotency-Key": "key-del-neither"},
    )
    _assert_tmf_error(neither, 403)

    # Admin removes own group's member → 204, then a second removal → 404.
    set_caller(ADMIN_CALLER)
    removed = call(
        "DELETE",
        f"{MEMBERS}/{member_id}",
        headers={"Idempotency-Key": "key-del-own-member"},
    )
    assert removed.status == 204
    assert removed.body is None
    again = call(
        "DELETE",
        f"{MEMBERS}/{member_id}",
        headers={"Idempotency-Key": "key-del-non-member"},
    )
    _assert_tmf_error(again, 404)


# ---------------------------------------------------------------------------
# userGroupAuthority: the probe
# ---------------------------------------------------------------------------


def test_group_authority_probe_shapes() -> None:
    """Spec: 'An authenticated caller with neither authority opens the screen
    or calls the authority probe' — 200 with exactly
    {platformAdmin, groupAdmin} booleans and no group/user data; admin,
    group-admin and neither shapes; Client 403; policy outage 503."""
    _seed_admin_group("Connectivity PMs", admins=["group-admin-contract-sub"])

    admin_probe = call("GET", AUTHORITY)
    assert admin_probe.status == 200, admin_probe.body
    assert set(admin_probe.body) == {
        "id",
        "href",
        "@type",
        "platformAdmin",
        "groupAdmin",
    }
    assert admin_probe.body["id"] == "authority"
    assert admin_probe.body["href"] == AUTHORITY
    assert admin_probe.body["@type"] == "UserGroupAuthority"
    assert admin_probe.body["platformAdmin"] is True
    assert admin_probe.body["groupAdmin"] is False
    assert "Connectivity PMs" not in str(admin_probe.body)

    set_caller(GROUP_ADMIN_CALLER)
    group_admin_probe = call("GET", AUTHORITY)
    assert group_admin_probe.status == 200
    assert group_admin_probe.body["platformAdmin"] is False
    assert group_admin_probe.body["groupAdmin"] is True
    assert set(group_admin_probe.body) == {
        "id",
        "href",
        "@type",
        "platformAdmin",
        "groupAdmin",
    }

    set_caller(PLAIN_USER_CALLER)
    neither_probe = call("GET", AUTHORITY)
    assert neither_probe.status == 200
    assert neither_probe.body["platformAdmin"] is False
    assert neither_probe.body["groupAdmin"] is False
    assert set(neither_probe.body) == {
        "id",
        "href",
        "@type",
        "platformAdmin",
        "groupAdmin",
    }

    # fields= selection never removes a required boolean.
    selected = call("GET", f"{AUTHORITY}?fields=platformAdmin")
    assert selected.status == 200
    assert "platformAdmin" in selected.body and "groupAdmin" in selected.body

    # Client token → 403.
    set_caller(M2M_CLIENT_CALLER)
    client_probe = call("GET", AUTHORITY)
    _assert_tmf_error(client_probe, 403)

    # Policy outage → 503 PolicyServiceUnavailable (fail closed).
    reset_harness()
    set_policy(raises=RuntimeError("VP timeout"))
    outage = call("GET", AUTHORITY)
    _assert_tmf_error(outage, 503)
    assert outage.body["reason"] == "PolicyServiceUnavailable"


# ---------------------------------------------------------------------------
# Idempotency-Key requirements and replays
# ---------------------------------------------------------------------------


def test_commands_require_idempotency_key() -> None:
    """Every POST/PATCH/DELETE of the new routes requires Idempotency-Key
    (400 MissingIdempotencyKey), with no change."""
    group_id = seed_group(
        "Connectivity PMs",
        admins=["group-admin-contract-sub"],
        members=["pm-two-contract-sub"],
    )
    member_id = table_rows("identity_user_group_member")[0]["id"]
    before_groups = len(table_rows("identity_user_group"))
    before_children = len(table_rows("identity_user_group_member"))

    create = call(
        "POST",
        GROUPS,
        json_body={
            "name": "No Key Group",
            "administrators": [{"id": "pm-contract-sub"}],
        },
    )
    rename = call("PATCH", f"{GROUPS}/{group_id}", json_body={"name": "Renamed"})
    delete = call("DELETE", f"{GROUPS}/{group_id}")
    add_member = call(
        "POST",
        MEMBERS,
        json_body={"group": {"id": str(group_id)}, "user": {"id": "pm-contract-sub"}},
    )
    remove_member = call("DELETE", f"{MEMBERS}/{member_id}")
    for result in (create, rename, delete, add_member, remove_member):
        _assert_tmf_error(result, 400)
        assert result.body["reason"] == "MissingIdempotencyKey"
    assert len(table_rows("identity_user_group")) == before_groups
    assert len(table_rows("identity_user_group_member")) == before_children


def test_get_with_idempotency_key_is_not_persisted() -> None:
    """A GET carrying an Idempotency-Key is never wrapped/persisted."""
    _seed_admin_group("Connectivity PMs", admins=["pm-contract-sub"])
    listed = call("GET", GROUPS, headers={"Idempotency-Key": "key-get-should-ignore"})
    assert listed.status == 200
    assert len(listed.body) == 1
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    scan = client.scan(TableName=IDEMPOTENCY_TABLE)
    assert scan.get("Items", []) == []


def test_error_response_shapes_for_statuses() -> None:
    """Every refusal is a TMF Error body (code/reason non-empty) with the
    correlation id echoed; 401 missing token, 403 deny, 400 validation, 404
    unknown, 409 conflict, 503 outage, 500 contained."""
    # 401 missing token.
    unauth = call("GET", GROUPS, headers={"Authorization": None})
    _assert_tmf_error(unauth, 401)

    # 403 Cedar deny.
    set_caller(PLAIN_USER_CALLER)
    denied = call("GET", GROUPS, headers={"X-Correlation-Id": "corr-deny-1"})
    _assert_tmf_error(denied, 403)
    assert denied.body["reason"] == "Forbidden"
    assert denied.headers["x-correlation-id"] == "corr-deny-1"

    # 404 unknown resource.
    reset_harness()
    missing = call(
        "DELETE",
        f"{GROUPS}/{UNKNOWN_UUID}",
        headers={"Idempotency-Key": "key-404-shape"},
    )
    _assert_tmf_error(missing, 404)
    assert missing.body["reason"] == "NotFound"

    # 409 conflict.
    group_id = seed_group(
        "Connectivity PMs",
        admins=["pm-contract-sub"],
        members=["pm-two-contract-sub"],
    )
    conflict = call(
        "PATCH",
        f"{GROUPS}/{group_id}",
        headers={"Idempotency-Key": "key-409-shape"},
        json_body={"administrators": []},
    )
    _assert_tmf_error(conflict, 409)
    assert conflict.body["reason"] == "Conflict"

    # 503 policy outage.
    reset_harness()
    set_policy(raises=RuntimeError("VP timeout"))
    outage = call("GET", GROUPS)
    _assert_tmf_error(outage, 503)
    assert outage.body["reason"] == "PolicyServiceUnavailable"
    reset_harness()

    # 500 contained: a deny-path audit-write failure stays denied (TM-05).
    set_caller(PLAIN_USER_CALLER)
    dsql()._fail_on = "INSERT INTO identity_audit_entry"
    contained = call("GET", GROUPS)
    _assert_tmf_error(contained, 500)
    assert contained.body["reason"] == "InternalServerError"
    assert "traceback" not in str(contained.body).lower()


def test_policy_standin_counts_calls_and_supports_on_call_injection() -> None:
    """Harness self-assertion (task 8.1): the store-independent policy
    stand-in evaluates allow/deny per the five permits, counts calls and
    supports ``set_policy(on_call=...)`` failure injection."""
    group_id = seed_group("Connectivity PMs", admins=["group-admin-contract-sub"])
    set_caller(GROUP_ADMIN_CALLER)
    assert call("GET", GROUPS).status == 200
    assert len(policy_calls()) == 1
    call_record = policy_calls()[0]
    assert call_record["action"]["actionId"] == "readUserGroup"
    assert call_record["context"]["administeredGroups"]["set"] == [
        {"string": str(group_id)}
    ]

    # A deny from the stand-in for a caller with no administered groups.
    set_caller(PLAIN_USER_CALLER)
    denied = call("GET", GROUPS)
    assert denied.status == 403

    # on_call failure injection: a policy outage on the next call → 503.
    reset_harness()

    def _fail_on_second(record: dict[str, object], number: int) -> None:
        if number == 2:
            raise RuntimeError("VP timeout injected by on_call")

    set_policy(on_call=_fail_on_second)
    assert call("GET", AUTHORITY).status == 200
    injected = call("GET", AUTHORITY)
    _assert_tmf_error(injected, 503)
    assert injected.body["reason"] == "PolicyServiceUnavailable"


# ---------------------------------------------------------------------------
# GET /user?search= contract cases (add-user-groups 1.3.0)
# ---------------------------------------------------------------------------


def test_user_search_validates_term_and_combines_with_status() -> None:
    """GET /user?search=: blank, whitespace-only and >100-char terms → 400;
    admin search matches active/disabled users by email substring; search +
    status combines by AND; disabled users absent for a non-admin; search
    absent keeps the delivered admin-only list."""
    # Blank / whitespace / too long → 400 before any VP call.
    for index, term in enumerate(("", "   ", "x" * 101)):
        result = call("GET", f"{USERS}?search={term}")
        _assert_tmf_error(result, 400)
        assert result.body["reason"] == "InvalidInput"
    assert policy_calls() == []

    # Admin search by email substring: active + disabled match.
    admin_search = call("GET", f"{USERS}?search=disabled@")
    assert admin_search.status == 200, admin_search.body
    assert [item["id"] for item in admin_search.body] == ["disabled-contract-sub"]
    assert admin_search.headers["x-total-count"] == "1"
    assert admin_search.headers["x-result-count"] == "1"
    assert "customer-a" not in str(admin_search.body)
    assert "roles" not in str(admin_search.body)

    # Admin search + status filter (AND).
    admin_active = call("GET", f"{USERS}?search=@example.com&status=active")
    assert admin_active.status == 200
    assert "disabled-contract-sub" not in [item["id"] for item in admin_active.body]
    assert "noemail-contract-sub" not in [item["id"] for item in admin_active.body]

    admin_disabled = call("GET", f"{USERS}?search=@example.com&status=disabled")
    assert [item["id"] for item in admin_disabled.body] == ["disabled-contract-sub"]

    # Group admin: active users only; status=disabled is 200 empty (no query).
    _seed_admin_group("Connectivity PMs", admins=["group-admin-contract-sub"])
    set_caller(GROUP_ADMIN_CALLER)
    group_admin_search = call("GET", f"{USERS}?search=pm")
    assert group_admin_search.status == 200, group_admin_search.body
    assert {item["id"] for item in group_admin_search.body} == {
        "pm-contract-sub",
        "pm-two-contract-sub",
    }
    assert all("roles" not in item and "customers" not in item for item in group_admin_search.body)

    disabled_for_group_admin = call("GET", f"{USERS}?search=disabled&status=disabled")
    assert disabled_for_group_admin.status == 200
    assert disabled_for_group_admin.body == []
    assert disabled_for_group_admin.headers["x-total-count"] == "0"

    # email IS NULL never matches.
    null_email = call("GET", f"{USERS}?search=noemail")
    assert null_email.status == 200
    assert null_email.body == []

    # LIKE wildcards are escaped: % / _ / \ never act as patterns.
    for term in ("%", "%p%", "pm_two%", "\\"):
        escaped = call("GET", f"{USERS}?search={term}")
        assert escaped.status == 200, escaped.body
        assert escaped.body == []

    # Neither authority → 403 with no user data.
    set_caller(PLAIN_USER_CALLER)
    denied = call("GET", f"{USERS}?search=pm-")
    _assert_tmf_error(denied, 403)
    assert "email" not in str(denied.body)

    # Client → 403.
    set_caller(M2M_CLIENT_CALLER)
    client = call("GET", f"{USERS}?search=pm-")
    _assert_tmf_error(client, 403)

    # search absent keeps the delivered admin-only list (non-admin denied).
    reset_harness()
    set_caller(PLAIN_USER_CALLER)
    no_search_non_admin = call("GET", USERS)
    _assert_tmf_error(no_search_non_admin, 403)
    reset_harness()
    no_search_admin = call("GET", USERS)
    assert no_search_admin.status == 200


# ---------------------------------------------------------------------------
# Group-deletion guard (assign-projects-through-user-groups, contract 1.4.0
# and identity-access › 'A user group that owns projects cannot be deleted').
#
# New, separate test functions: the delivered 204 assertions in
# test_admin_deletes_user_group stay exact and unedited — the harness's
# healthy guard double answers 200 with X-Total-Count: 0, so the delivered
# delete runs the delivered transaction.
# ---------------------------------------------------------------------------

_GUARD_TOKEN = "Bearer contract-token"


def _guard_url(group_id: object) -> str:
    return (
        f"{PM_GUARD_VALID_BASE}{PM_GUARD_COLLECTION_PATH}"
        f"?ownerGroupId={group_id}&fields=id,name&limit=10"
    )


def test_delete_group_owning_projects_is_409_group_owns_projects(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Spec: 'Deleting a group that owns a project is refused' — 409 with a
    TMF Error (reason GroupOwnsProjects), the exact bounded message naming the
    projects and the group, one forwarded-token guard read with the URL of
    design › Deletion-guard flow, the group and its children unchanged, no
    audit row, one warning log with group id, count and correlation id."""
    group_id = seed_group(
        "Connectivity PMs",
        admins=["group-admin-contract-sub"],
        members=["pm-two-contract-sub"],
        covered_customers=["customer-b"],
    )
    set_pm_guard_projects(
        [("proj-1", "Acme Phase 3"), ("proj-2", "Globex rollout")],
        total=5,
    )
    audit_before = len(table_rows("identity_audit_entry"))
    traceparent = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="identity_access.groups"):
        refused = call(
            "DELETE",
            f"{GROUPS}/{group_id}",
            headers={
                "Idempotency-Key": "key-guard-409",
                "X-Correlation-Id": "corr-guard-409",
                "traceparent": traceparent,
            },
        )
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "GroupOwnsProjects"
    assert refused.body["status"] == "409"
    assert refused.body["message"] == (
        "User group 'Connectivity PMs' owns projects: "
        "proj-1 (Acme Phase 3), proj-2 (Globex rollout), and 3 more"
    )
    assert refused.headers.get("x-correlation-id") == "corr-guard-409"

    # One forwarded-token guard read: fixed URL, caller's token, correlation
    # id and traceparent propagated.
    requests = pm_guard_requests()
    assert len(requests) == 1
    assert requests[0]["url"] == _guard_url(group_id)
    assert requests[0]["headers"]["Authorization"] == _GUARD_TOKEN
    assert requests[0]["headers"]["X-Correlation-Id"] == "corr-guard-409"
    assert requests[0]["headers"]["traceparent"] == traceparent

    # Nothing deleted: group + children + coverage intact, no audit row.
    assert [row["name"] for row in table_rows("identity_user_group")] == [
        "Connectivity PMs"
    ]
    assert [row["user_id"] for row in table_rows("identity_user_group_admin")] == [
        "group-admin-contract-sub"
    ]
    assert [row["user_id"] for row in table_rows("identity_user_group_member")] == [
        "pm-two-contract-sub"
    ]
    assert [
        row["customer_key"] for row in table_rows("identity_user_group_customer")
    ] == ["customer-b"]
    assert len(table_rows("identity_audit_entry")) == audit_before
    assert not [
        row
        for row in table_rows("identity_audit_entry")
        if row.get("action") == "userGroup.delete"
    ]

    # One warning log carrying the group id, count and correlation id only.
    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and record.name.endswith("groups")
    ]
    assert len(warnings) == 1
    record = warnings[0]
    assert record.group_id == str(group_id)
    assert record.count == 5
    assert record.correlation_id == "corr-guard-409"
    assert "contract-token" not in caplog.text

    # The refused key is not consumed: after the projects are reassigned the
    # same Idempotency-Key runs the delivered delete transaction (204).
    set_pm_guard_empty()
    retried = call(
        "DELETE",
        f"{GROUPS}/{group_id}",
        headers={"Idempotency-Key": "key-guard-409"},
    )
    assert retried.status == 204
    assert retried.body is None
    assert table_rows("identity_user_group") == []
    assert [
        row["action"]
        for row in table_rows("identity_audit_entry")
        if row.get("action") == "userGroup.delete"
    ] == ["userGroup.delete"]


def test_delete_group_owning_many_projects_is_bounded_to_ten_listed_and_120_char_names() -> (
    None
):
    """Spec: 'Deleting a group that owns a project is refused' — the message
    lists at most 10 projects, each name truncated to 120 characters, and
    reports ``N = total - listed`` from ``X-Total-Count``."""
    group_id = seed_group("Connectivity PMs", admins=["group-admin-contract-sub"])
    long_name = "P" * 150
    projects = [
        {"id": f"proj-{index:02d}", "name": long_name} for index in range(1, 13)
    ]
    set_pm_guard_projects(projects, total=25)
    refused = call(
        "DELETE",
        f"{GROUPS}/{group_id}",
        headers={"Idempotency-Key": "key-guard-bounded"},
    )
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "GroupOwnsProjects"
    message = refused.body["message"]
    assert message.startswith("User group 'Connectivity PMs' owns projects: ")
    assert message.endswith(", and 15 more")
    prefix = "User group 'Connectivity PMs' owns projects: "
    listed_text = message[len(prefix) : -len(", and 15 more")]
    listed = listed_text.split(", ")
    assert len(listed) == 10
    assert listed[0] == f"proj-01 ({'P' * 120})"
    assert listed[-1] == f"proj-10 ({'P' * 120})"
    assert "proj-11" not in message
    assert "P" * 121 not in message
    # Nothing deleted.
    assert len(table_rows("identity_user_group")) == 1


@pytest.mark.parametrize(
    "failure",
    [
        "status401",
        "status403",
        "status404",
        "status500",
        "timeout",
        "connection_error",
        "redirect",
        "malformed_body",
        "missing_total_header",
        "oversized_body",
    ],
)
def test_delete_group_guard_read_failures_are_503_and_delete_nothing(
    failure: str,
) -> None:
    """Spec: 'Deleting a group that owns a project is refused' / contract 1.4.0
    DELETE 503 — any guard read failure (401/403/404/500, timeout, connection
    error, redirect, malformed body, missing X-Total-Count, oversize body)
    answers 503 ``ServiceUnavailable`` ``The project-management service is
    unreachable; the user group was not deleted``, deletes nothing and writes
    no audit row; one request is made and no redirect is followed."""
    group_id = seed_group(
        "Connectivity PMs",
        admins=["group-admin-contract-sub"],
        members=["pm-two-contract-sub"],
        covered_customers=["customer-b"],
    )
    audit_before = len(table_rows("identity_audit_entry"))
    if failure.startswith("status"):
        set_pm_guard_status(int(failure[len("status") :]))
    elif failure == "timeout":
        set_pm_guard_timeout()
    elif failure == "connection_error":
        set_pm_guard_raises(ConnectionError("connection refused"))
    elif failure == "redirect":
        set_pm_guard_redirect("https://evil.example/steal")
    elif failure == "malformed_body":
        set_pm_guard_malformed_body()
    elif failure == "missing_total_header":
        set_pm_guard_body("[{\"id\": \"proj-1\", \"name\": \"Acme\"}]", status=200)
    elif failure == "oversized_body":
        set_pm_guard_body(
            "[" + " " * (256 * 1024) + "]",
            status=200,
            headers={"X-Total-Count": "0"},
        )

    refused = call(
        "DELETE",
        f"{GROUPS}/{group_id}",
        headers={"Idempotency-Key": f"key-guard-503-{failure}"},
    )
    _assert_tmf_error(refused, 503)
    assert refused.body["reason"] == "ServiceUnavailable"
    assert refused.body["message"] == PM_GUARD_UNREACHABLE_MESSAGE
    assert refused.headers.get("x-correlation-id")

    # Exactly one request, to the fixed API Gateway host — a redirect was not
    # followed and the token never reached another host.
    requests = pm_guard_requests()
    assert len(requests) == 1
    assert requests[0]["url"] == _guard_url(group_id)
    assert all("evil.example" not in request["url"] for request in requests)

    # Nothing deleted, no audit row, and the key is reusable.
    assert [row["name"] for row in table_rows("identity_user_group")] == [
        "Connectivity PMs"
    ]
    assert len(table_rows("identity_user_group_admin")) == 1
    assert len(table_rows("identity_user_group_member")) == 1
    assert len(table_rows("identity_user_group_customer")) == 1
    assert len(table_rows("identity_audit_entry")) == audit_before

    set_pm_guard_empty()
    retried = call(
        "DELETE",
        f"{GROUPS}/{group_id}",
        headers={"Idempotency-Key": f"key-guard-503-{failure}"},
    )
    assert retried.status == 204
    assert table_rows("identity_user_group") == []


def test_delete_group_guard_refuses_malformed_ssm_value_with_no_request_no_token(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """ADV-3 / design › Deletion-guard flow step 4: a resolved SSM value
    outside ``^https://[0-9a-z]{10}.execute-api.us-east-2.amazonaws.com/?$``
    (``http://``, another host, a port, userinfo, a path, a query, a fragment,
    a non-URL, the empty string) is refused 503 ``The policy configuration is
    unavailable`` before any request is made: no request is recorded, the
    Authorization header was sent on zero requests, nothing is deleted, the
    value is never logged and never cached (the key stays reusable)."""
    group_id = seed_group(
        "Connectivity PMs",
        admins=["group-admin-contract-sub"],
        members=["pm-two-contract-sub"],
    )
    audit_before = len(table_rows("identity_audit_entry"))
    for index, value in enumerate(PM_GUARD_MALFORMED_VALUES):
        set_pm_endpoint_parameter(value)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="identity_access"):
            refused = call(
                "DELETE",
                f"{GROUPS}/{group_id}",
                headers={"Idempotency-Key": f"key-guard-ssm-{index}"},
            )
        _assert_tmf_error(refused, 503)
        assert refused.body["reason"] == "ServiceUnavailable"
        assert refused.body["message"] == PM_GUARD_POLICY_CONFIGURATION_MESSAGE
        # No request was made and no token was sent.
        assert pm_guard_requests() == []
        assert pm_guard_parameter_calls()[-1] == PM_GUARD_PARAMETER_NAME
        assert all(
            "Authorization" not in request["headers"]
            for request in pm_guard_requests()
        )
        # The malformed value and the token never reach the log or the body.
        if value:
            assert value not in caplog.text
            assert value not in str(refused.body)
        assert "contract-token" not in caplog.text
        assert "contract-token" not in str(refused.body)
        # Nothing deleted.
        assert len(table_rows("identity_user_group")) == 1
        assert len(table_rows("identity_user_group_admin")) == 1
        assert len(table_rows("identity_user_group_member")) == 1
        assert len(table_rows("identity_audit_entry")) == audit_before

    # The rejected value is not cached: the healthy value now performs the
    # read and the key is reusable (204).
    set_pm_endpoint_parameter(PM_GUARD_VALID_BASE)
    recovered = call(
        "DELETE",
        f"{GROUPS}/{group_id}",
        headers={"Idempotency-Key": "key-guard-ssm-0"},
    )
    assert recovered.status == 204
    assert len(pm_guard_requests()) == 1
    assert pm_guard_requests()[0]["headers"]["Authorization"] == _GUARD_TOKEN


def test_delete_group_guard_refuses_missing_env_and_ssm_read_error_without_request() -> (
    None
):
    """ADV-3: a missing ``GALAXY_PM_API_ENDPOINT_PARAMETER`` and an SSM
    ``GetParameter`` failure each answer 503 ``The policy configuration is
    unavailable`` with no parameter value to validate, no request made, no
    token sent and nothing deleted."""
    group_id = seed_group("Connectivity PMs", admins=["group-admin-contract-sub"])

    # Missing env var: the parameter is never read, no request made.
    unset_pm_endpoint_parameter_env()
    missing_env = call(
        "DELETE",
        f"{GROUPS}/{group_id}",
        headers={"Idempotency-Key": "key-guard-noenv"},
    )
    _assert_tmf_error(missing_env, 503)
    assert missing_env.body["message"] == PM_GUARD_POLICY_CONFIGURATION_MESSAGE
    assert pm_guard_parameter_calls() == []
    assert pm_guard_requests() == []
    assert len(table_rows("identity_user_group")) == 1

    # SSM read failure: parameter read attempted, still no request, no token.
    reset_harness()
    group_id = seed_group("Connectivity PMs", admins=["group-admin-contract-sub"])
    set_pm_endpoint_parameter_error(RuntimeError("ssm unavailable"))
    ssm_failed = call(
        "DELETE",
        f"{GROUPS}/{group_id}",
        headers={"Idempotency-Key": "key-guard-ssmerror"},
    )
    _assert_tmf_error(ssm_failed, 503)
    assert ssm_failed.body["message"] == PM_GUARD_POLICY_CONFIGURATION_MESSAGE
    assert pm_guard_parameter_calls() == [PM_GUARD_PARAMETER_NAME]
    assert pm_guard_requests() == []
    assert all(
        "Authorization" not in request["headers"]
        for request in pm_guard_requests()
    )
    assert "contract-token" not in str(ssm_failed.body)
    assert len(table_rows("identity_user_group")) == 1


def test_delete_group_guard_empty_result_runs_delivered_delete_with_forwarded_headers() -> (
    None
):
    """Spec: 'A group that owns no project still deletes as delivered' — the
    healthy guard read (200, X-Total-Count 0, empty list) forwards the caller's
    token, correlation id and traceparent, then the delivered delete runs:
    204, children and group gone, one ``userGroup.delete`` audit row."""
    group_id = seed_group(
        "Connectivity PMs",
        admins=["group-admin-contract-sub"],
        members=["pm-two-contract-sub"],
        covered_customers=["customer-b"],
    )
    traceparent = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    deleted = call(
        "DELETE",
        f"{GROUPS}/{group_id}",
        headers={
            "Idempotency-Key": "key-guard-empty-204",
            "X-Correlation-Id": "corr-guard-empty",
            "traceparent": traceparent,
        },
    )
    assert deleted.status == 204
    assert deleted.body is None
    requests = pm_guard_requests()
    assert len(requests) == 1
    assert requests[0]["url"] == _guard_url(group_id)
    assert requests[0]["headers"]["Authorization"] == _GUARD_TOKEN
    assert requests[0]["headers"]["X-Correlation-Id"] == "corr-guard-empty"
    assert requests[0]["headers"]["traceparent"] == traceparent

    assert table_rows("identity_user_group") == []
    assert table_rows("identity_user_group_admin") == []
    assert table_rows("identity_user_group_member") == []
    assert table_rows("identity_user_group_customer") == []
    assert [
        row["action"]
        for row in table_rows("identity_audit_entry")
        if row.get("action") == "userGroup.delete"
    ] == ["userGroup.delete"]
