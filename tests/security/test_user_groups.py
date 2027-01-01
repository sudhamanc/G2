"""Security tests: user groups, group-admin authority and effective coverage
(the add-user-groups identity-access threat-model controls; task 8.3).

Drives the **real** ``identity_access.router.handler`` through
``tests/contract/identity_wsgi.py`` (the WSGI harness). The harness policy fake
evaluates the five additive Cedar actions store-independently (the exact
permit semantics of design › Security and IAM): admin via ``adminFullAccess``;
group admin only when ``context.administeredGroups`` contains
``context.targetGroup`` (item/membership) or is non-empty (collection /
directory search); caller with neither authority denied; any Client denied by
``principal is User``.

Covered controls: non-admin denied on every admin operation; group admin
allowed only on own-group read and own-group membership add/remove and
refused on rename/admins/customers/another or unknown group; no existence
oracle; caller with neither authority refused with no data; group-admin user
search returns ``User`` fields only; group-admin authority never opens the
delivered admin resources; M2M Client 403 on every new route; policy outage
503 fail closed; deny-path audit-write failure contained 500; Cedar denial
audit rows (actor/target/outcome/correlation); no audit row for 400/404/409;
success audit action strings; accepted self-add (R-1) audited; audit rows
carry no email (R-5); reserved context keys rejected before any VP call;
idempotency principal-scoped/replay/failed-key-reusable; refusal bodies
TMF-only with no count headers; refusal logs carry no search term, email or
payload (R-6).

Run::

    uv run pytest tests/security/test_user_groups.py -q
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))

from identity_wsgi import (
    ADMIN_CALLER,
    GROUP_ADMIN_CALLER,
    M2M_CLIENT_CALLER,
    PLAIN_USER_CALLER,
    PM_GUARD_MALFORMED_VALUES,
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
    restore_pm_endpoint_parameter_env,
    seed_group,
    set_caller,
    set_pm_endpoint_parameter,
    set_pm_guard_empty,
    set_pm_guard_projects,
    set_pm_guard_status,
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

_TMF_ERROR_KEYS = {"code", "reason", "message", "status", "@baseType", "@schemaLocation"}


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
    # Refusal bodies carry only TMF Error keys: no data, no count headers.
    assert set(result.body) <= _TMF_ERROR_KEYS, result.body
    assert "x-total-count" not in result.headers
    assert "x-result-count" not in result.headers
    # No group/user/order data leaked.
    assert "items" not in str(result.body).lower()
    assert result.headers.get("x-correlation-id")


def _group_audits() -> list[dict[str, object]]:
    return [
        row
        for row in table_rows("identity_audit_entry")
        if row.get("action") != "assignment.create"
    ]


def _seed_group(
    name: str = "Connectivity PMs",
    *,
    admins: list[str] | None = None,
    members: list[str] | None = None,
    covered_customers: list[str] | None = None,
) -> str:
    return str(
        seed_group(
            name,
            admins=admins
            if admins is not None
            else ["group-admin-contract-sub"],
            members=members or [],
            covered_customers=covered_customers or [],
        )
    )


# ---------------------------------------------------------------------------
# Admin-operation boundary: non-admin denied 403 with no change
# ---------------------------------------------------------------------------


def test_non_admin_denied_403_no_change_on_every_admin_operation() -> None:
    """Spec 'Non-admin cannot manage groups': create, rename, delete, admins
    and customers are refused 403 with no change and a denied audit row."""
    group_id = _seed_group("Connectivity PMs", admins=["pm-contract-sub"])
    set_caller(GROUP_ADMIN_CALLER)

    attempts = [
        call(
            "POST",
            GROUPS,
            headers={"Idempotency-Key": "key-sec-create", "X-Correlation-Id": "corr-create"},
            json_body={
                "name": "Another Group",
                "administrators": [{"id": "pm-contract-sub"}],
            },
        ),
        call(
            "PATCH",
            f"{GROUPS}/{group_id}",
            headers={"Idempotency-Key": "key-sec-rename", "X-Correlation-Id": "corr-rename"},
            json_body={"name": "Renamed"},
        ),
        call(
            "PATCH",
            f"{GROUPS}/{group_id}",
            headers={"Idempotency-Key": "key-sec-admins", "X-Correlation-Id": "corr-admins"},
            json_body={"administrators": [{"id": "group-admin-contract-sub"}]},
        ),
        call(
            "PATCH",
            f"{GROUPS}/{group_id}",
            headers={"Idempotency-Key": "key-sec-customers", "X-Correlation-Id": "corr-cust"},
            json_body={"coveredCustomers": [{"id": "customer-b"}]},
        ),
        call(
            "DELETE",
            f"{GROUPS}/{group_id}",
            headers={"Idempotency-Key": "key-sec-delete", "X-Correlation-Id": "corr-delete"},
        ),
    ]
    for result in attempts:
        _assert_tmf_error(result, 403)
        assert result.body["reason"] == "Forbidden"

    # No change: one group, one admin, no covered customers.
    assert len(table_rows("identity_user_group")) == 1
    assert table_rows("identity_user_group")[0]["name"] == "Connectivity PMs"
    assert [row["user_id"] for row in table_rows("identity_user_group_admin")] == [
        "pm-contract-sub"
    ]
    assert table_rows("identity_user_group_customer") == []

    denied = [row for row in _group_audits() if row["action"] == "request.denied"]
    assert len(denied) == 5
    assert all(row["actor"] == GROUP_ADMIN_CALLER.subject for row in denied)
    assert all(row["outcome"] == "denied" for row in denied)
    assert {row["correlation_id"] for row in denied} == {
        "corr-create",
        "corr-rename",
        "corr-admins",
        "corr-cust",
        "corr-delete",
    }


# ---------------------------------------------------------------------------
# Group-admin boundary: own group only; no group-admin CRUD; no oracle
# ---------------------------------------------------------------------------


def test_group_admin_allowed_only_own_group_read_and_membership() -> None:
    """Group admin reads own group and adds/removes members of that group;
    refused 403 (no change, request.denied) on rename, admins, covered
    customers, another group and an unknown group."""
    own = _seed_group(
        "Own Group",
        admins=["group-admin-contract-sub"],
        covered_customers=["customer-a"],
    )
    other = _seed_group(
        "Other Group", admins=["pm-contract-sub"], covered_customers=["customer-a"]
    )
    set_caller(GROUP_ADMIN_CALLER)

    # Allowed: own-group read.
    own_read = call("GET", f"{GROUPS}/{own}")
    assert own_read.status == 200, own_read.body
    assert own_read.body["name"] == "Own Group"

    # Allowed: add and remove a member of own group.
    added = call(
        "POST",
        MEMBERS,
        headers={"Idempotency-Key": "key-ga-add"},
        json_body={"group": {"id": own}, "user": {"id": "pm-two-contract-sub"}},
    )
    assert added.status == 201, added.body
    member_id = added.body["id"]
    removed = call(
        "DELETE",
        f"{MEMBERS}/{member_id}",
        headers={"Idempotency-Key": "key-ga-remove"},
    )
    assert removed.status == 204

    # Refused: rename, admins, covered customers on own group.
    rename = call(
        "PATCH",
        f"{GROUPS}/{own}",
        headers={"Idempotency-Key": "key-ga-rename"},
        json_body={"name": "Hijacked"},
    )
    _assert_tmf_error(rename, 403)
    admins = call(
        "PATCH",
        f"{GROUPS}/{own}",
        headers={"Idempotency-Key": "key-ga-admins"},
        json_body={"administrators": [{"id": "pm-two-contract-sub"}]},
    )
    _assert_tmf_error(admins, 403)
    customers = call(
        "PATCH",
        f"{GROUPS}/{own}",
        headers={"Idempotency-Key": "key-ga-customers"},
        json_body={"coveredCustomers": [{"id": "customer-a"}, {"id": "customer-b"}]},
    )
    _assert_tmf_error(customers, 403)

    # Refused: another group read and membership add; unknown group.
    other_read = call("GET", f"{GROUPS}/{other}")
    _assert_tmf_error(other_read, 403)
    assert "Other Group" not in str(other_read.body)
    other_add = call(
        "POST",
        MEMBERS,
        headers={"Idempotency-Key": "key-ga-other-add"},
        json_body={"group": {"id": other}, "user": {"id": "pm-two-contract-sub"}},
    )
    _assert_tmf_error(other_add, 403)
    unknown_read = call("GET", f"{GROUPS}/{UNKNOWN_UUID}")
    _assert_tmf_error(unknown_read, 403)
    unknown_add = call(
        "POST",
        MEMBERS,
        headers={"Idempotency-Key": "key-ga-unknown-add"},
        json_body={"group": {"id": UNKNOWN_UUID}, "user": {"id": "pm-two-contract-sub"}},
    )
    _assert_tmf_error(unknown_add, 403)

    # No change anywhere.
    own_row = next(
        row for row in table_rows("identity_user_group") if str(row["id"]) == own
    )
    assert own_row["name"] == "Own Group"
    assert [row["user_id"] for row in table_rows("identity_user_group_admin")] == [
        "group-admin-contract-sub",
        "pm-contract-sub",
    ]
    other_members = [
        row
        for row in table_rows("identity_user_group_member")
        if str(row["group_id"]) == other
    ]
    assert other_members == []
    assert table_rows("identity_user_group_member") == []

    denied = [row for row in _group_audits() if row["action"] == "request.denied"]
    assert len(denied) == 7
    assert all(row["outcome"] == "denied" for row in denied)


def test_no_existence_oracle_for_group_admin_admin_gets_404() -> None:
    """Unknown and other-group ids produce the identical 403 for a group admin;
    only an admin distinguishes unknown/malformed (404)."""
    own = _seed_group("Own Group", admins=["group-admin-contract-sub"])
    other = _seed_group("Other Group", admins=["pm-contract-sub"])
    set_caller(GROUP_ADMIN_CALLER)

    other_result = call("GET", f"{GROUPS}/{other}")
    unknown_result = call("GET", f"{GROUPS}/{UNKNOWN_UUID}")
    _assert_tmf_error(other_result, 403)
    _assert_tmf_error(unknown_result, 403)
    assert other_result.body == unknown_result.body
    assert str(other) not in str(other_result.body)
    assert table_rows("identity_user_group") != []
    assert own != other

    # Group admin: DELETE unknown holds member id and another group's member
    # produce the identical 403.
    other_member = seed_group(
        "Member Group",
        admins=["pm-contract-sub"],
        members=["pm-two-contract-sub"],
    )
    other_member_id = next(
        row["id"]
        for row in table_rows("identity_user_group_member")
        if str(row["group_id"]) == str(other_member)
    )
    unknown_delete = call(
        "DELETE",
        f"{MEMBERS}/{UNKNOWN_UUID}",
        headers={"Idempotency-Key": "key-oracle-unknown-del"},
    )
    other_delete = call(
        "DELETE",
        f"{MEMBERS}/{other_member_id}",
        headers={"Idempotency-Key": "key-oracle-other-del"},
    )
    _assert_tmf_error(unknown_delete, 403)
    _assert_tmf_error(other_delete, 403)
    assert unknown_delete.body == other_delete.body
    assert len(table_rows("identity_user_group_member")) == 1

    # Admin: unknown and malformed → 404.
    set_caller(ADMIN_CALLER)
    _assert_tmf_error(call("GET", f"{GROUPS}/{UNKNOWN_UUID}"), 404)
    _assert_tmf_error(call("GET", f"{GROUPS}/not-a-uuid"), 404)
    _assert_tmf_error(
        call(
            "DELETE",
            f"{GROUPS}/{UNKNOWN_UUID}",
            headers={"Idempotency-Key": "key-admin-unknown-del"},
        ),
        404,
    )
    _assert_tmf_error(
        call(
            "DELETE",
            f"{GROUPS}/not-a-uuid",
            headers={"Idempotency-Key": "key-admin-malformed-del"},
        ),
        404,
    )


def test_caller_with_neither_authority_refused_with_no_data_on_group_reads() -> None:
    """Spec: a caller with neither admin nor group-admin authority cannot read
    groups or search users (403 with no data); the authority probe is 200 with
    booleans only."""
    group_id = _seed_group(
        "Connectivity PMs",
        admins=["group-admin-contract-sub"],
        members=["pm-two-contract-sub"],
        covered_customers=["customer-b"],
    )
    set_caller(PLAIN_USER_CALLER)

    listed = call("GET", GROUPS)
    _assert_tmf_error(listed, 403)
    assert "Connectivity PMs" not in str(listed.body)
    assert group_id not in str(listed.body)
    direct = call("GET", f"{GROUPS}/{group_id}")
    _assert_tmf_error(direct, 403)
    assert "Connectivity PMs" not in str(direct.body)
    search = call("GET", f"{USERS}?search=pm")
    _assert_tmf_error(search, 403)
    assert "pm-two@example.com" not in str(search.body)

    probe = call("GET", AUTHORITY)
    assert probe.status == 200
    assert probe.body == {
        "id": "authority",
        "href": AUTHORITY,
        "@type": "UserGroupAuthority",
        "platformAdmin": False,
        "groupAdmin": False,
    }
    assert "Connectivity PMs" not in str(probe.body)
    assert "customer-b" not in str(probe.body)


# ---------------------------------------------------------------------------
# Group-admin directory search scope and disclosure
# ---------------------------------------------------------------------------


def test_group_admin_search_returns_user_fields_only_and_no_leak() -> None:
    """Group-admin search returns active users' directory fields only (no
    roles or direct customers); status=disabled is empty; email IS NULL never
    matches; LIKE wildcards are escaped; logs carry no search term or email."""
    _seed_group("Connectivity PMs", admins=["group-admin-contract-sub"])
    set_caller(GROUP_ADMIN_CALLER)

    result = call("GET", f"{USERS}?search=pm")
    assert result.status == 200, result.body
    assert {item["id"] for item in result.body} == {
        "pm-contract-sub",
        "pm-two-contract-sub",
    }
    for item in result.body:
        assert set(item) <= {
            "id",
            "href",
            "@type",
            "email",
            "status",
            # assign-projects-through-user-groups: User 1.4.0 additive
            # display fields (recorded name/email/identifier and the user's
            # groups) — still no roles or direct customer assignments.
            "displayName",
            "userGroups",
            "createdAt",
            "updatedAt",
        }
        assert item["status"] == "active"
        assert "roles" not in item
        assert "customers" not in item
    assert "customer-a" not in str(result.body)

    disabled = call("GET", f"{USERS}?search=pm&status=disabled")
    assert disabled.status == 200
    assert disabled.body == []
    assert disabled.headers["x-total-count"] == "0"

    no_email = call("GET", f"{USERS}?search=noemail")
    assert no_email.status == 200
    assert no_email.body == []

    for term in ("%", "%p%", "pm_two%", "\\", "pm%"):
        escaped = call("GET", f"{USERS}?search={term}")
        assert escaped.status == 200, escaped.body
        assert escaped.body == []


def test_refusal_and_search_logs_carry_no_search_term_email_or_payload(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """R-6 / I-4: structured logs never carry the search term, an email or a
    request payload — correlation id, method/path and action/target only."""
    _seed_group("Connectivity PMs", admins=["group-admin-contract-sub"])
    set_caller(GROUP_ADMIN_CALLER)
    caplog.set_level(logging.DEBUG)
    term = "pm-two@example.com"
    result = call("GET", f"{USERS}?search={term}")
    assert result.status == 200, result.body
    assert term not in caplog.text
    assert "pm-two@example.com" not in caplog.text
    assert "search=" not in caplog.text

    set_caller(PLAIN_USER_CALLER)
    payload_marker = "SENTINEL-PAYLOAD-DO-NOT-LOG-9f86d081"
    denied = call(
        "POST",
        GROUPS,
        headers={"Idempotency-Key": "key-log-check"},
        json_body={
            "name": payload_marker,
            "administrators": [{"id": "pm-contract-sub"}],
        },
    )
    assert denied.status == 403
    assert payload_marker not in caplog.text
    assert "customer-b" not in caplog.text


# ---------------------------------------------------------------------------
# Delivered admin resources stay admin-only under group-admin authority
# ---------------------------------------------------------------------------


def test_group_admin_authority_never_opens_delivered_admin_resources() -> None:
    """I-2 / E-3: a group admin remains denied 403 on userRole,
    customerAssignment, programAssignment and auditEntry (manageIdentity /
    readAudit unchanged, admin only), with no data."""
    group_id = _seed_group(
        "Connectivity PMs",
        admins=["group-admin-contract-sub"],
        members=["pm-two-contract-sub"],
        covered_customers=["customer-b"],
    )
    set_caller(GROUP_ADMIN_CALLER)
    for path in (
        f"{BASE}/userRole",
        f"{BASE}/customerAssignment",
        f"{BASE}/programAssignment",
        f"{BASE}/auditEntry",
        f"{BASE}/role",
        f"{USERS}/pm-contract-sub",
    ):
        result = call("GET", path)
        _assert_tmf_error(result, 403)
        assert "pm-contract-sub" not in str(result.body)
        assert "customer-a" not in str(result.body)
        assert "corr-" not in str(result.body)
    assert group_id  # group admin designation is real (own group readable)
    assert call("GET", f"{GROUPS}/{group_id}").status == 200

    # auditEntry reads stay admin-only: admin sees rows, group admin does not.
    set_caller(ADMIN_CALLER)
    audits = call("GET", f"{BASE}/auditEntry")
    assert audits.status == 200, audits.body
    assert audits.headers.get("x-total-count")
    assert "pm-two@example.com" not in str(audits.body)


# ---------------------------------------------------------------------------
# M2M Client denied on every new route and the authority probe
# ---------------------------------------------------------------------------


def test_m2m_client_is_403_on_every_new_route_and_probe() -> None:
    """E-7 / S-2: every new permit is guarded ``principal is User``; a Client
    token is refused 403 on every userGroup, userGroupMember, authority and
    search route with no data."""
    group_id = _seed_group("Connectivity PMs", admins=["pm-contract-sub"])
    set_caller(M2M_CLIENT_CALLER)

    keyed = [
        ("POST", GROUPS, {"name": "Client Group", "administrators": [{"id": "pm-contract-sub"}]}),
        ("PATCH", f"{GROUPS}/{group_id}", {"name": "Client Rename"}),
        ("DELETE", f"{GROUPS}/{group_id}", None),
        ("POST", MEMBERS, {"group": {"id": group_id}, "user": {"id": "pm-contract-sub"}}),
        ("DELETE", f"{MEMBERS}/{UNKNOWN_UUID}", None),
    ]
    for method, path, body in keyed:
        result = call(
            method,
            path,
            headers={"Idempotency-Key": "key-m2m-client"},
            json_body=body,
        )
        _assert_tmf_error(result, 403)

    for path in (GROUPS, AUTHORITY, f"{USERS}?search=pm", f"{GROUPS}/{group_id}"):
        result = call("GET", path)
        _assert_tmf_error(result, 403)
    assert len(table_rows("identity_user_group")) == 1
    assert table_rows("identity_user_group_member") == []


# ---------------------------------------------------------------------------
# Fail-closed: policy outage, reserved keys, deny-path audit failure
# ---------------------------------------------------------------------------


def test_policy_outage_and_force_fail_are_503_fail_closed_no_change() -> None:
    """D-3 / E-12: an injected VP failure and GALAXY_POLICY_FORCE_FAIL=true
    fail closed 503 PolicyServiceUnavailable, no change, request.unavailable
    audit row."""
    group_id = _seed_group("Connectivity PMs", admins=["group-admin-contract-sub"])
    set_caller(GROUP_ADMIN_CALLER)

    set_policy(raises=RuntimeError("VP timeout"))
    add = call(
        "POST",
        MEMBERS,
        headers={"Idempotency-Key": "key-outage-add", "X-Correlation-Id": "corr-outage-1"},
        json_body={"group": {"id": group_id}, "user": {"id": "pm-two-contract-sub"}},
    )
    _assert_tmf_error(add, 503)
    assert add.body["reason"] == "PolicyServiceUnavailable"
    assert table_rows("identity_user_group_member") == []

    unavailable = [
        row for row in _group_audits() if row["action"] == "request.unavailable"
    ]
    assert len(unavailable) == 1
    assert unavailable[0]["actor"] == GROUP_ADMIN_CALLER.subject
    assert unavailable[0]["target"] == "UserGroupMember"
    assert unavailable[0]["outcome"] == "failed"
    assert unavailable[0]["correlation_id"] == "corr-outage-1"

    # GALAXY_POLICY_FORCE_FAIL=true forces the same fail-closed path without
    # calling the policy client.
    reset_harness()
    set_caller(ADMIN_CALLER)
    import os

    previous = os.environ.get("GALAXY_POLICY_FORCE_FAIL")
    os.environ["GALAXY_POLICY_FORCE_FAIL"] = "true"
    try:
        forced = call(
            "POST",
            GROUPS,
            headers={"Idempotency-Key": "key-force-fail"},
            json_body={
                "name": "Forced Group",
                "administrators": [{"id": "pm-contract-sub"}],
            },
        )
    finally:
        if previous is None:
            os.environ.pop("GALAXY_POLICY_FORCE_FAIL", None)
        else:
            os.environ["GALAXY_POLICY_FORCE_FAIL"] = previous
    _assert_tmf_error(forced, 503)
    assert forced.body["reason"] == "PolicyServiceUnavailable"
    assert policy_calls() == []
    assert table_rows("identity_user_group") == []
    assert any(
        row["action"] == "request.unavailable"
        and row["target"] == "UserGroup"
        and row["outcome"] == "failed"
        for row in _group_audits()
    )


def test_reserved_context_keys_rejected_before_any_vp_call_or_audit() -> None:
    """S-3: administeredGroups and targetGroup are reserved context keys; a
    call site passing them through extra_context raises ValueError before any
    VP call or audit row."""
    from galaxy_common import policy
    from galaxy_common.auth import Caller, use_caller

    assert {"administeredGroups", "targetGroup"} <= set(policy._RESERVED_CONTEXT_KEYS)
    caller = Caller(kind="user", subject="s3-probe-sub", roles=())
    for key in ("administeredGroups", "targetGroup"):
        with use_caller(caller), pytest.raises(ValueError, match="reserved key"):
            policy.authorize(
                action="readUserGroup",
                resource="UserGroup",
                extra_context={key: "g-1"},
            )
    assert policy_calls() == []
    assert _group_audits() == []


def test_deny_path_audit_write_failure_is_contained_500_request_stays_denied() -> None:
    """TM-05: a failure writing the denial audit row is contained as a TMF 500
    while the request stays denied (no data)."""
    set_caller(PLAIN_USER_CALLER)
    dsql()._fail_on = "INSERT INTO identity_audit_entry"
    result = call("GET", GROUPS)
    _assert_tmf_error(result, 500)
    assert result.body["reason"] == "InternalServerError"
    assert "Connectivity" not in str(result.body)
    assert "traceback" not in str(result.body).lower()
    assert not any(
        row["action"] == "request.denied" for row in _group_audits()
    )


# ---------------------------------------------------------------------------
# Audit trail: denied/success actions, no audit for 400/404/409, no email
# ---------------------------------------------------------------------------


def test_cedar_denials_write_request_denied_with_actor_target_outcome_and_corr() -> None:
    """R-1/R-2: every Cedar denial writes request.denied with the verified
    actor, the resource/target, outcome denied and the request correlation id."""
    own = _seed_group("Own Group", admins=["group-admin-contract-sub"])
    other = _seed_group("Other Group", admins=["pm-contract-sub"])
    set_caller(PLAIN_USER_CALLER)
    collection = call("GET", GROUPS, headers={"X-Correlation-Id": "corr-collection"})
    directory = call(
        "GET", f"{USERS}?search=pm", headers={"X-Correlation-Id": "corr-directory"}
    )
    _assert_tmf_error(collection, 403)
    _assert_tmf_error(directory, 403)

    set_caller(GROUP_ADMIN_CALLER)
    item = call(
        "GET", f"{GROUPS}/{other}", headers={"X-Correlation-Id": "corr-item"}
    )
    rename = call(
        "PATCH",
        f"{GROUPS}/{own}",
        headers={"Idempotency-Key": "key-deny-rename", "X-Correlation-Id": "corr-rename"},
        json_body={"name": "X"},
    )
    delete_unknown = call(
        "DELETE",
        f"{MEMBERS}/{UNKNOWN_UUID}",
        headers={"Idempotency-Key": "key-deny-del", "X-Correlation-Id": "corr-member"},
    )
    _assert_tmf_error(item, 403)
    _assert_tmf_error(rename, 403)
    _assert_tmf_error(delete_unknown, 403)

    set_caller(M2M_CLIENT_CALLER)
    probe = call("GET", AUTHORITY, headers={"X-Correlation-Id": "corr-authority"})
    _assert_tmf_error(probe, 403)

    by_corr = {
        row["correlation_id"]: row
        for row in _group_audits()
        if row["action"] == "request.denied"
    }
    assert set(by_corr) == {
        "corr-collection",
        "corr-directory",
        "corr-item",
        "corr-rename",
        "corr-member",
        "corr-authority",
    }
    assert by_corr["corr-collection"]["target"] == "UserGroupCollection"
    assert by_corr["corr-collection"]["actor"] == PLAIN_USER_CALLER.subject
    assert by_corr["corr-directory"]["target"] == "UserDirectory"
    assert by_corr["corr-item"]["target"] == f"UserGroup:{other}"
    assert by_corr["corr-rename"]["target"] == f"UserGroup:{own}"
    assert by_corr["corr-member"]["target"] == f"UserGroupMember:{UNKNOWN_UUID}"
    assert by_corr["corr-authority"]["target"] == "UserGroupAuthority"
    assert all(row["outcome"] == "denied" for row in by_corr.values())


def test_validation_and_conflict_refusals_write_no_audit_row() -> None:
    """Design: 400/404/409 handler refusals (including non-member removal) write
    no audit row; no change."""
    group_id = _seed_group(
        "Connectivity PMs",
        admins=["pm-contract-sub"],
        members=["pm-two-contract-sub"],
    )
    member_id = table_rows("identity_user_group_member")[0]["id"]
    before = len(table_rows("identity_audit_entry"))

    invalid = call(
        "POST",
        GROUPS,
        headers={"Idempotency-Key": "key-noaudit-invalid"},
        json_body={"name": "", "administrators": [{"id": "pm-contract-sub"}]},
    )
    unknown = call(
        "DELETE",
        f"{GROUPS}/{UNKNOWN_UUID}",
        headers={"Idempotency-Key": "key-noaudit-unknown"},
    )
    conflict = call(
        "PATCH",
        f"{GROUPS}/{group_id}",
        headers={"Idempotency-Key": "key-noaudit-conflict"},
        json_body={"administrators": []},
    )
    non_member = call(
        "DELETE",
        f"{MEMBERS}/{member_id}",
        headers={"Idempotency-Key": "key-noaudit-remove"},
    )
    assert invalid.status == 400
    assert unknown.status == 404
    assert conflict.status == 409
    assert non_member.status == 204

    # Only the non-member removal, which is a success, writes its audit row.
    after = table_rows("identity_audit_entry")
    assert len(after) == before + 1
    assert after[-1]["action"] == "userGroup.member.remove"


def test_successful_group_changes_write_expected_audit_actions_and_targets() -> None:
    """R-1: every group mutation writes the expected action string targeting
    the group id, outcome success, with the request correlation id, actor;
    audit rows carry no email (R-5)."""
    set_caller(ADMIN_CALLER)
    created = call(
        "POST",
        GROUPS,
        headers={"Idempotency-Key": "key-audit-create", "X-Correlation-Id": "corr-audit-1"},
        json_body={
            "name": "Audit Group",
            "administrators": [{"id": "pm-contract-sub"}],
            "members": [{"id": "pm-two-contract-sub"}],
            "coveredCustomers": [{"id": "customer-a"}],
        },
    )
    assert created.status == 201, created.body
    group_id = created.body["id"]

    updated = call(
        "PATCH",
        f"{GROUPS}/{group_id}",
        headers={"Idempotency-Key": "key-audit-update", "X-Correlation-Id": "corr-audit-2"},
        json_body={
            "name": "Audit Group Renamed",
            "administrators": [{"id": "pm-contract-sub"}, {"id": "group-admin-contract-sub"}],
            "members": [],
            "coveredCustomers": [{"id": "customer-a"}, {"id": "customer-b"}],
        },
    )
    assert updated.status == 200, updated.body

    # Group admin adds and removes a member of the audited group.
    set_caller(GROUP_ADMIN_CALLER)
    added = call(
        "POST",
        MEMBERS,
        headers={"Idempotency-Key": "key-audit-add", "X-Correlation-Id": "corr-audit-3"},
        json_body={"group": {"id": group_id}, "user": {"id": "pm-two-contract-sub"}},
    )
    assert added.status == 201, added.body
    removed = call(
        "DELETE",
        f"{MEMBERS}/{added.body['id']}",
        headers={"Idempotency-Key": "key-audit-remove", "X-Correlation-Id": "corr-audit-4"},
    )
    assert removed.status == 204

    set_caller(ADMIN_CALLER)
    deleted = call(
        "DELETE",
        f"{GROUPS}/{group_id}",
        headers={"Idempotency-Key": "key-audit-delete", "X-Correlation-Id": "corr-audit-5"},
    )
    assert deleted.status == 204

    rows = [row for row in _group_audits() if row["action"].startswith("userGroup.")]
    actions = {row["action"] for row in rows}
    assert actions == {
        "userGroup.create",
        "userGroup.rename",
        "userGroup.admins.update",
        "userGroup.members.update",
        "userGroup.customers.update",
        "userGroup.member.add",
        "userGroup.member.remove",
        "userGroup.delete",
    }
    assert all(row["outcome"] == "success" for row in rows)
    assert all(str(row["target"]) == group_id for row in rows)
    assert all(row["created_at"] for row in rows)
    assert {row["correlation_id"] for row in rows} == {
        "corr-audit-1",
        "corr-audit-2",
        "corr-audit-3",
        "corr-audit-4",
        "corr-audit-5",
    }
    # R-5: audit rows carry no email address.
    assert all("@example.com" not in str(row) for row in table_rows("identity_audit_entry"))


def test_group_admin_self_add_and_any_user_add_accepted_and_audited() -> None:
    """E-4 / R-1 accepted owner model: a group admin may add themselves and any
    active user to a group they administer; both succeed and are audited so the
    platform admin can see the roster and audit trail and revoke."""
    group_id = _seed_group("Connectivity PMs", admins=["group-admin-contract-sub"])
    set_caller(GROUP_ADMIN_CALLER)
    self_add = call(
        "POST",
        MEMBERS,
        headers={"Idempotency-Key": "key-self-add", "X-Correlation-Id": "corr-self-add"},
        json_body={
            "group": {"id": group_id},
            "user": {"id": "group-admin-contract-sub"},
        },
    )
    assert self_add.status == 201, self_add.body
    other_add = call(
        "POST",
        MEMBERS,
        headers={"Idempotency-Key": "key-other-add", "X-Correlation-Id": "corr-other-add"},
        json_body={
            "group": {"id": group_id},
            "user": {"id": "pm-two-contract-sub"},
        },
    )
    assert other_add.status == 201, other_add.body

    # The roster shows both memberships (admin-readable mitigation).
    set_caller(ADMIN_CALLER)
    roster = call("GET", f"{GROUPS}/{group_id}")
    assert roster.status == 200
    assert sorted(ref["user"]["id"] for ref in roster.body["members"]) == [
        "group-admin-contract-sub",
        "pm-two-contract-sub",
    ]
    rows = [
        row
        for row in _group_audits()
        if row["action"] == "userGroup.member.add"
    ]
    assert len(rows) == 2
    assert all(row["actor"] == GROUP_ADMIN_CALLER.subject for row in rows)
    assert all(str(row["target"]) == group_id for row in rows)
    assert all(row["outcome"] == "success" for row in rows)
    assert {row["correlation_id"] for row in rows} == {"corr-self-add", "corr-other-add"}


# ---------------------------------------------------------------------------
# Idempotency: principal-scoped, replay without second write, failed key
# reusable
# ---------------------------------------------------------------------------


def test_idempotency_replay_and_cross_principal_independence() -> None:
    """T-7: a replay with the same key returns the stored response with no
    second write; the same key used by a different principal is an independent
    record."""
    set_caller(ADMIN_CALLER)
    body = {
        "name": "Idempotent Group",
        "administrators": [{"id": "pm-contract-sub"}],
    }
    first = call("POST", GROUPS, headers={"Idempotency-Key": "key-shared-1"}, json_body=body)
    assert first.status == 201, first.body
    replay = call(
        "POST",
        GROUPS,
        headers={"Idempotency-Key": "key-shared-1", "X-Correlation-Id": "corr-replay-sec"},
        json_body=body,
    )
    assert replay.status == 201
    assert replay.body == first.body
    assert replay.headers["x-correlation-id"] == "corr-replay-sec"
    assert len(table_rows("identity_user_group")) == 1
    assert len([row for row in _group_audits() if row["action"] == "userGroup.create"]) == 1

    # A different principal using the same key gets an independent record.
    group_id = first.body["id"]
    _seed_group(
        "Second Group", admins=["group-admin-contract-sub"]
    )
    set_caller(GROUP_ADMIN_CALLER)
    # Use =GROUP_ADMIN_CALLER= on a fresh group ID (its own group) with the
    # same key value as the admin's create key.
    other_group_id = next(
        row["id"]
        for row in table_rows("identity_user_group")
        if str(row["id"]) != str(group_id)
    )
    member_add = call(
        "POST",
        MEMBERS,
        headers={"Idempotency-Key": "key-shared-1"},
        json_body={
            "group": {"id": str(other_group_id)},
            "user": {"id": "pm-two-contract-sub"},
        },
    )
    assert member_add.status == 201, member_add.body
    assert len(table_rows("identity_user_group_member")) == 1


def test_failed_command_key_is_reusable_after_503() -> None:
    """D-4 / T-7: a failed command does not consume its Idempotency-Key, so the
    same key after a transient 503 executes exactly once."""
    set_caller(ADMIN_CALLER)
    set_policy(raises=RuntimeError("VP timeout"))
    failed = call(
        "POST",
        GROUPS,
        headers={"Idempotency-Key": "key-retry-after-503"},
        json_body={
            "name": "Retry Group",
            "administrators": [{"id": "pm-contract-sub"}],
        },
    )
    assert failed.status == 503
    assert table_rows("identity_user_group") == []

    # Policy recovers; the same key now executes (the key was not consumed).
    reset_harness()
    set_caller(ADMIN_CALLER)
    retried = call(
        "POST",
        GROUPS,
        headers={"Idempotency-Key": "key-retry-after-503"},
        json_body={
            "name": "Retry Group",
            "administrators": [{"id": "pm-contract-sub"}],
        },
    )
    assert retried.status == 201, retried.body
    assert len(table_rows("identity_user_group")) == 1
    assert len([row for row in _group_audits() if row["action"] == "userGroup.create"]) == 1


# ---------------------------------------------------------------------------
# Group-deletion guard security controls (assign-projects-through-user-groups,
# task 8.1; threat-model S-4, T-11, T-14, I-8, RP-3, D-4, E-10, RR-1, RR-3,
# ADV-1, ADV-3).
#
# New, separate test functions: the delivered admin group delete and the
# delivered userGroup.delete audit-set assertion stay unchanged (the harness
# guard double answers 200 with X-Total-Count: 0 by default).
# ---------------------------------------------------------------------------

_GUARD_TOKEN = "Bearer contract-token"


class _RecordingMetrics:
    """Records Powertools ``add_metric`` calls made by the groups module."""

    def __init__(self) -> None:
        self.records: list[tuple[str, str, float]] = []

    def add_metric(self, name: str, unit: str, value: float) -> None:
        self.records.append((name, unit, value))

    def add_dimension(self, *_args: object, **_kwargs: object) -> None:
        return None

    def count(self, name: str) -> float:
        return sum(value for metric, _unit, value in self.records if metric == name)


def _install_metrics(monkeypatch: pytest.MonkeyPatch) -> _RecordingMetrics:
    from identity_access import groups as groups_module

    recorder = _RecordingMetrics()
    monkeypatch.setattr(groups_module, "_metrics", recorder)
    return recorder


def test_delete_guard_non_admin_and_unknown_group_refused_before_any_guard_request() -> (
    None
):
    """S-4 / RP-3: a non-admin caller is refused 403 by the Cedar gate before
    any load and before the guard read (no SSM read, no project-management
    request, no token forwarded); the refusal body is identical for a known and
    an unknown group (no existence oracle). An admin naming an unknown group
    gets 404 before the guard read (no request, no parameter read)."""
    group_id = _seed_group(
        "Connectivity PMs",
        admins=["group-admin-contract-sub"],
        members=["pm-two-contract-sub"],
        covered_customers=["customer-b"],
    )
    set_caller(GROUP_ADMIN_CALLER)

    known = call(
        "DELETE",
        f"{GROUPS}/{group_id}",
        headers={"Idempotency-Key": "key-guard-nonadmin-known", "X-Correlation-Id": "corr-k"},
    )
    unknown = call(
        "DELETE",
        f"{GROUPS}/{UNKNOWN_UUID}",
        headers={"Idempotency-Key": "key-guard-nonadmin-unknown", "X-Correlation-Id": "corr-u"},
    )
    _assert_tmf_error(known, 403)
    _assert_tmf_error(unknown, 403)
    assert known.body == unknown.body
    # No data leaked, no guard request, no parameter read, no token forwarded.
    assert "Connectivity PMs" not in str(known.body)
    assert pm_guard_requests() == []
    assert pm_guard_parameter_calls() == []
    assert len(table_rows("identity_user_group")) == 1
    assert len(table_rows("identity_user_group_admin")) == 1
    assert len(table_rows("identity_user_group_member")) == 1
    assert all(
        row["action"] == "request.denied" for row in _group_audits()
    )
    assert len(_group_audits()) == 2

    # Admin naming an unknown group: 404 before the guard (no request).
    reset_harness()
    set_caller(ADMIN_CALLER)
    unknown_admin = call(
        "DELETE",
        f"{GROUPS}/{UNKNOWN_UUID}",
        headers={"Idempotency-Key": "key-guard-admin-unknown"},
    )
    _assert_tmf_error(unknown_admin, 404)
    assert pm_guard_requests() == []
    assert pm_guard_parameter_calls() == []


def test_delete_guard_409_and_503_delete_nothing_write_no_audit_and_emit_metric(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D-4 / E-10 / S-4: a 409 GroupOwnsProjects and a 503 unreachable both
    leave the group, its admins, members and coverage intact and write no
    `userGroup.delete` audit row (and no request.denied row: the guard is not
    a policy denial); the 409 emits exactly one `group_deletion_blocked`
    metric, the 503 none; a refused command publishes no event (identity-access
    emits no events)."""
    metrics = _install_metrics(monkeypatch)
    group_id = _seed_group(
        "Connectivity PMs",
        admins=["group-admin-contract-sub"],
        members=["pm-two-contract-sub"],
        covered_customers=["customer-b"],
    )
    set_pm_guard_projects([("proj-1", "Acme Phase 3")], total=1)
    refused = call(
        "DELETE",
        f"{GROUPS}/{group_id}",
        headers={"Idempotency-Key": "key-guard-sec-409", "X-Correlation-Id": "corr-sec-409"},
    )
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "GroupOwnsProjects"
    assert metrics.count("group_deletion_blocked") == 1
    assert _group_audits() == []
    assert len(table_rows("identity_user_group")) == 1
    assert len(table_rows("identity_user_group_admin")) == 1
    assert len(table_rows("identity_user_group_member")) == 1
    assert len(table_rows("identity_user_group_customer")) == 1

    # 503 unreachable: nothing deleted, no audit row, no metric.
    metrics.records.clear()
    set_pm_guard_status(500)
    failed = call(
        "DELETE",
        f"{GROUPS}/{group_id}",
        headers={"Idempotency-Key": "key-guard-sec-503", "X-Correlation-Id": "corr-sec-503"},
    )
    _assert_tmf_error(failed, 503)
    assert failed.body["message"] == PM_GUARD_UNREACHABLE_MESSAGE
    assert metrics.count("group_deletion_blocked") == 0
    assert _group_audits() == []
    assert len(table_rows("identity_user_group")) == 1
    assert len(table_rows("identity_user_group_admin")) == 1
    assert len(table_rows("identity_user_group_member")) == 1
    assert len(table_rows("identity_user_group_customer")) == 1
    assert "contract-token" not in str(failed.body)

    # A refused key is reusable after recovery: the healthy guard runs the
    # delete and writes exactly one userGroup.delete audit row.
    set_pm_guard_empty()
    recovered = call(
        "DELETE",
        f"{GROUPS}/{group_id}",
        headers={"Idempotency-Key": "key-guard-sec-503"},
    )
    assert recovered.status == 204
    assert table_rows("identity_user_group") == []
    assert [
        row["action"] for row in _group_audits() if row["action"] == "userGroup.delete"
    ] == ["userGroup.delete"]


def test_delete_guard_malformed_ssm_value_never_logged_and_sends_no_token(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """ADV-3: each malformed/missing SSM value fails closed 503
    `The policy configuration is unavailable` with no project-management
    request and no token sent; the malformed value and the token never appear
    in the logs or the response; nothing is deleted and no audit row or
    blocked metric is written."""
    metrics = _install_metrics(monkeypatch)
    group_id = _seed_group(
        "Connectivity PMs",
        admins=["group-admin-contract-sub"],
        members=["pm-two-contract-sub"],
    )
    for index, value in enumerate(PM_GUARD_MALFORMED_VALUES):
        set_pm_endpoint_parameter(value)
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="identity_access"):
            refused = call(
                "DELETE",
                f"{GROUPS}/{group_id}",
                headers={
                    "Idempotency-Key": f"key-guard-sec-ssm-{index}",
                    "X-Correlation-Id": f"corr-sec-ssm-{index}",
                },
            )
        _assert_tmf_error(refused, 503)
        assert refused.body["reason"] == "ServiceUnavailable"
        assert refused.body["message"] == PM_GUARD_POLICY_CONFIGURATION_MESSAGE
        assert pm_guard_requests() == []
        assert all(
            "Authorization" not in request["headers"]
            for request in pm_guard_requests()
        )
        if value:
            assert value not in caplog.text
            assert value not in str(refused.body)
        assert "contract-token" not in caplog.text
        assert "contract-token" not in str(refused.body)
        assert _group_audits() == []
        assert metrics.count("group_deletion_blocked") == 0
        assert len(table_rows("identity_user_group")) == 1
        assert len(table_rows("identity_user_group_admin")) == 1
        assert len(table_rows("identity_user_group_member")) == 1

    # Missing env var: also no request, no token, nothing deleted.
    unset_pm_endpoint_parameter_env()
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="identity_access"):
        no_env = call(
            "DELETE",
            f"{GROUPS}/{group_id}",
            headers={"Idempotency-Key": "key-guard-sec-noenv"},
        )
    _assert_tmf_error(no_env, 503)
    assert no_env.body["message"] == PM_GUARD_POLICY_CONFIGURATION_MESSAGE
    assert pm_guard_requests() == []
    assert "contract-token" not in caplog.text
    assert len(table_rows("identity_user_group")) == 1

    # The healthy value is accepted, not cached from the rejected ones: the
    # delete now succeeds with the guard read forwarding the caller's token.
    restore_pm_endpoint_parameter_env()
    set_pm_endpoint_parameter(PM_GUARD_VALID_BASE)
    deleted = call(
        "DELETE",
        f"{GROUPS}/{group_id}",
        headers={"Idempotency-Key": "key-guard-sec-ssm-0"},
    )
    assert deleted.status == 204
    requests = pm_guard_requests()
    assert len(requests) == 1
    assert requests[0]["headers"]["Authorization"] == _GUARD_TOKEN
