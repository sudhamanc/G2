"""Unit tests for the ``user`` handler (task 4.3) and the group-admin user
directory search extension of ``GET /user`` (add-user-groups task 3.4).

Covers the delivered task's verify criterion: deactivate → ``disabled`` +
audit entry, already-disabled → 409, non-admin 403; plus the ``search``
extension:

- a group admin lists matching **active** users with their email only (no
  role or direct-customer field), an admin searches every matching user;
- a caller with neither authority and a Client token are refused 403 with no
  data and no existence oracle;
- blank/whitespace/over-100-character ``search`` and invalid ``status`` are
  400 ``InvalidInput`` before any Cedar call;
- ``search`` is trimmed and matched case-insensitively on ``email`` only (never
  user id); ``email IS NULL`` never matches; LIKE wildcards ``%``/``_``/``\\``
  are escaped and never act as patterns;
- ``search`` combines with ``status`` by AND; a non-admin's effective status is
  ``active`` so ``search=…&status=disabled`` is 200 empty with no query;
- paging, ``fields=`` and ``X-Total-Count``/``X-Result-Count`` behave as
  delivered;
- a policy outage fails closed 503 ``PolicyServiceUnavailable`` with one
  ``request.unavailable`` audit row targeting ``UserDirectory``;
- with ``search`` absent the delivered ``manageIdentity`` admin-only list is
  unchanged.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any
from urllib.parse import urlencode

import pytest
from galaxy_common.auth import use_caller
from galaxy_common.handler import TmfRequest, parse_request
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from identity_access_fakedb import FakeDSQL
from identity_access_principals import (
    ADMIN,
    GROUP_ADMIN,
    M2M,
    PM,
    USER,
    GroupPolicyClient,
)

from identity_access import deps
from identity_access.users import deactivate_user, handler

BASE = "/tmf-api/identityAccessManagement/v1"
USER_PATH = f"{BASE}/user"


class FakeLambdaContext:
    function_name = "identity-users-test"

    def get_remaining_time_in_millis(self) -> int:
        return 300000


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


# ---------------------------------------------------------------------------
# GET /user?search= — group-admin directory search (add-user-groups task 3.4)
# ---------------------------------------------------------------------------

_ALLOWED_USER_KEYS = frozenset(
    {"id", "href", "@type", "email", "status", "createdAt", "updatedAt"}
)


def _seed_directory_user(
    dsql: FakeDSQL, sub: str, email: str | None, status: str = "active"
) -> None:
    dsql.seed(
        "identity_user",
        [
            {
                "id": uuid.uuid4(),
                "user_id": sub,
                "email": email,
                "status": status,
                "created_at": "2026-12-04T10:00:00+00:00",
                "updated_at": "2026-12-04T10:00:00+00:00",
            }
        ],
    )


def _user_event(
    *, query: str = "", headers: dict[str, str] | None = None
) -> dict[str, Any]:
    return make_api_event(
        method="GET", path=USER_PATH, query_string=query, headers=headers
    )


def _audit_rows(dsql: FakeDSQL) -> list[dict[str, Any]]:
    return list(dsql.tables.get("identity_audit_entry", []))


def _policy_calls() -> list[dict[str, Any]]:
    client = deps.get_vp_client()
    assert client is not None
    return list(client.calls)  # type: ignore[attr-defined]


def test_search_directory__group_admin_lists_active_matching_users_email_only(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """A group admin searching the directory sees matching **active** users
    with their email addresses only — never roles or direct assignments."""
    dsql.seed_user_group("Connectivity PMs", admins=[GROUP_ADMIN.subject])
    _seed_directory_user(dsql, "pm-1", "pm-1@example.internal", "active")
    _seed_directory_user(dsql, "pm-2", "pm-2@example.internal", "active")
    _seed_directory_user(dsql, "pm-3", "pm-3@example.internal", "disabled")
    _seed_directory_user(dsql, "pm-noemail", None, "active")
    # Role and direct-customer rows exist for a matching user; the search
    # response must carry neither.
    dsql.seed(
        "identity_customer_assignment",
        [
            {
                "id": uuid.uuid4(),
                "user_id": "pm-1",
                "customer_key": "customer-a",
            }
        ],
    )
    deps.set_vp_client(GroupPolicyClient())
    as_caller(GROUP_ADMIN)
    result = handler(
        _user_event(
            query=urlencode({"search": "pm-"}), headers={"X-Correlation-Id": "c-1"}
        ),
        FakeLambdaContext(),
    )
    assert result["statusCode"] == 200
    assert result["headers"]["x-correlation-id"] == "c-1"
    assert result["headers"]["x-total-count"] == "2"
    assert result["headers"]["x-result-count"] == "2"
    items = json.loads(result["body"])
    assert [item["id"] for item in items] == ["pm-1", "pm-2"]
    for item in items:
        assert item["@type"] == "User"
        assert item["status"] == "active"
        assert item["email"].endswith("@example.internal")
        assert set(item) <= _ALLOWED_USER_KEYS
        assert "roles" not in item and "customer" not in item
    # One Cedar decision: searchDirectoryUsers on the UserDirectory, with the
    # caller's administered groups in context and no targetGroup.
    calls = _policy_calls()
    assert len(calls) == 1
    assert calls[0]["action"]["actionId"] == "searchDirectoryUsers"
    assert calls[0]["resource"]["entityType"] == "UserDirectory"
    assert calls[0]["context"]["administeredGroups"] == {
        "set": [{"string": str(dsql.tables["identity_user_group"][0]["id"])}]
    }
    assert "targetGroup" not in calls[0]["context"]


def test_search_directory__admin_searches_every_matching_user(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """A platform admin searches every matching user, including disabled ones."""
    _seed_directory_user(dsql, "galaxy-pm", "galaxy-pm@example.internal", "active")
    _seed_directory_user(dsql, "pm-1", "pm-1@example.internal", "active")
    _seed_directory_user(dsql, "pm-2", "pm-2@example.internal", "disabled")
    deps.set_vp_client(GroupPolicyClient())
    as_caller(ADMIN)
    result = handler(
        _user_event(query=urlencode({"search": "example"})), FakeLambdaContext()
    )
    assert result["statusCode"] == 200
    items = json.loads(result["body"])
    assert [item["id"] for item in items] == ["galaxy-pm", "pm-1", "pm-2"]
    assert result["headers"]["x-total-count"] == "3"
    assert result["headers"]["x-result-count"] == "3"
    calls = _policy_calls()
    assert len(calls) == 1
    assert calls[0]["action"]["actionId"] == "searchDirectoryUsers"
    assert calls[0]["resource"]["entityType"] == "UserDirectory"
    assert "administeredGroups" not in calls[0]["context"]


def test_search_directory__admin_status_filter_combines_with_search_by_and(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """For an admin ``search`` combines with ``status`` by AND."""
    _seed_directory_user(dsql, "pm-1", "pm-1@example.internal", "active")
    _seed_directory_user(dsql, "pm-2", "pm-2@example.internal", "disabled")
    _seed_directory_user(dsql, "other", "other@example.internal", "disabled")
    deps.set_vp_client(GroupPolicyClient())
    as_caller(ADMIN)
    result = handler(
        _user_event(query=urlencode({"search": "pm-", "status": "disabled"})),
        FakeLambdaContext(),
    )
    assert result["statusCode"] == 200
    items = json.loads(result["body"])
    assert [item["id"] for item in items] == ["pm-2"]
    assert result["headers"]["x-total-count"] == "1"
    assert result["headers"]["x-result-count"] == "1"


def test_search_directory__caller_with_neither_authority_is_403_no_data(
    dsql: FakeDSQL, as_caller: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """A caller with neither admin nor group-admin authority is refused 403 by
    Cedar before any directory query, with no data and no log of the search
    term or an email."""
    dsql.seed_user_group("Connectivity PMs", admins=["other-sub"])
    _seed_directory_user(dsql, "pm-secret", "pm-secret@example.internal", "active")
    deps.set_vp_client(GroupPolicyClient())
    as_caller(USER)
    term = "directory-secret"
    with caplog.at_level(logging.DEBUG):
        result = handler(
            _user_event(query=urlencode({"search": term})), FakeLambdaContext()
        )
    assert result["statusCode"] == 403
    body = json.loads(result["body"])
    assert body["reason"] == "Forbidden"
    assert body.get("code")
    assert "email" not in result["body"]
    assert "x-total-count" not in result["headers"]
    assert "x-result-count" not in result["headers"]
    calls = _policy_calls()
    assert len(calls) == 1
    assert calls[0]["action"]["actionId"] == "searchDirectoryUsers"
    assert calls[0]["resource"]["entityType"] == "UserDirectory"
    assert calls[0]["context"]["administeredGroups"] == {"set": []}
    # No directory search query ran.
    assert dsql.sql_for("lower(email)") == []
    audits = _audit_rows(dsql)
    assert len(audits) == 1
    assert audits[0]["action"] == "request.denied"
    assert audits[0]["target"] == "UserDirectory"
    assert audits[0]["outcome"] == "denied"
    # Refusal logs carry no search term and no email.
    logged = caplog.text
    assert term not in logged
    assert "pm-secret@example.internal" not in logged


def test_search_directory__client_token_is_403_without_group_read(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """A Client (M2M) token holds no permit for ``searchDirectoryUsers`` → 403
    and no administered-groups read runs."""
    dsql.seed_user_group("Connectivity PMs", admins=[GROUP_ADMIN.subject])
    _seed_directory_user(dsql, "pm-1", "pm-1@example.internal", "active")
    deps.set_vp_client(GroupPolicyClient())
    as_caller(M2M)
    result = handler(
        _user_event(query=urlencode({"search": "pm-"})), FakeLambdaContext()
    )
    assert result["statusCode"] == 403
    body = json.loads(result["body"])
    assert body["reason"] == "Forbidden"
    assert "email" not in result["body"]
    assert "x-total-count" not in result["headers"]
    assert dsql.sql_for("identity_user_group_admin") == []
    assert dsql.sql_for("lower(email)") == []
    calls = _policy_calls()
    assert len(calls) == 1
    assert calls[0]["action"]["actionId"] == "searchDirectoryUsers"
    assert calls[0]["resource"]["entityType"] == "UserDirectory"
    assert "administeredGroups" not in calls[0]["context"]
    audits = _audit_rows(dsql)
    assert len(audits) == 1
    assert audits[0]["action"] == "request.denied"
    assert audits[0]["target"] == "UserDirectory"


def test_search_directory__invalid_search_and_status_are_400_before_policy_call(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """Blank, whitespace-only and over-100-character ``search`` values — and an
    invalid ``status`` — are 400 ``InvalidInput`` before any Cedar call."""
    _seed_directory_user(dsql, "pm-1", "pm-1@example.internal", "active")
    deps.set_vp_client(GroupPolicyClient())
    as_caller(ADMIN)
    invalid_queries = [
        "search=",
        "search=%20%20",
        urlencode({"search": "a" * 101}),
        urlencode({"search": "pm-1", "status": "bogus"}),
    ]
    for query in invalid_queries:
        result = handler(_user_event(query=query), FakeLambdaContext())
        assert result["statusCode"] == 400, query
        body = json.loads(result["body"])
        assert body["reason"] == "InvalidInput"
        assert "email" not in result["body"]
    assert _policy_calls() == []
    assert dsql.sql_for("lower(email)") == []


def test_search_directory__search_is_trimmed_before_matching(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """Surrounding whitespace on ``search`` is trimmed before the LIKE match."""
    _seed_directory_user(dsql, "pm-1", "pm-1@example.internal", "active")
    deps.set_vp_client(GroupPolicyClient())
    as_caller(ADMIN)
    result = handler(
        _user_event(query=urlencode({"search": "  pm-1  "})), FakeLambdaContext()
    )
    assert result["statusCode"] == 200
    items = json.loads(result["body"])
    assert [item["id"] for item in items] == ["pm-1"]
    # The pattern is built from the trimmed, lower-cased term.
    executed = dsql.sql_for("lower(email)")
    assert executed and executed[0][1] == ("%pm-1%",)


def test_search_directory__group_admin_with_disabled_status_is_200_empty_and_no_query(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """For a non-admin the effective status is ``active``, so
    ``search=…&status=disabled`` is 200 with zero items and no search query."""
    dsql.seed_user_group("Connectivity PMs", admins=[GROUP_ADMIN.subject])
    _seed_directory_user(dsql, "pm-1", "pm-1@example.internal", "active")
    _seed_directory_user(dsql, "pm-2", "pm-2@example.internal", "disabled")
    deps.set_vp_client(GroupPolicyClient())
    as_caller(GROUP_ADMIN)
    result = handler(
        _user_event(query=urlencode({"search": "pm-", "status": "disabled"})),
        FakeLambdaContext(),
    )
    assert result["statusCode"] == 200
    assert json.loads(result["body"]) == []
    assert result["headers"]["x-total-count"] == "0"
    assert result["headers"]["x-result-count"] == "0"
    # The Cedar decision still ran; the search query did not.
    assert len(_policy_calls()) == 1
    assert dsql.sql_for("lower(email)") == []


def test_search_directory__no_match_is_200_empty(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """A valid term that matches nobody is 200 with an empty page and zero
    counts (not an error)."""
    _seed_directory_user(dsql, "pm-1", "pm-1@example.internal", "active")
    deps.set_vp_client(GroupPolicyClient())
    as_caller(ADMIN)
    result = handler(
        _user_event(query=urlencode({"search": "nobody-matches-this"})),
        FakeLambdaContext(),
    )
    assert result["statusCode"] == 200
    assert json.loads(result["body"]) == []
    assert result["headers"]["x-total-count"] == "0"
    assert result["headers"]["x-result-count"] == "0"


def test_search_directory__email_null_never_matches(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """A user with ``email IS NULL`` never matches when ``search`` is present."""
    _seed_directory_user(dsql, "pm-noemail", None, "active")
    _seed_directory_user(dsql, "pm-1", "pm-1@example.internal", "active")
    deps.set_vp_client(GroupPolicyClient())
    as_caller(ADMIN)
    result = handler(
        _user_event(query=urlencode({"search": "example"})), FakeLambdaContext()
    )
    assert result["statusCode"] == 200
    items = json.loads(result["body"])
    assert [item["id"] for item in items] == ["pm-1"]
    assert result["headers"]["x-total-count"] == "1"


def test_search_directory__matches_email_only_never_user_id(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """Matching is on ``email`` only — a user id containing the term does not
    match, and no role or assignment table is joined."""
    _seed_directory_user(dsql, "pm-needle", "other@example.internal", "active")
    _seed_directory_user(dsql, "u-1", "pm-needle@example.internal", "active")
    deps.set_vp_client(GroupPolicyClient())
    as_caller(ADMIN)
    result = handler(
        _user_event(query=urlencode({"search": "pm-needle"})), FakeLambdaContext()
    )
    assert result["statusCode"] == 200
    items = json.loads(result["body"])
    assert [item["id"] for item in items] == ["u-1"]
    assert dsql.sql_for("identity_role") == []
    assert dsql.sql_for("identity_user_role") == []


def test_search_directory__like_wildcards_are_escaped(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """``%``, ``_`` and ``\\`` in the term are escaped so they match literally
    and never act as LIKE patterns."""
    _seed_directory_user(dsql, "u-pct", "PM%1@Example.Internal", "active")
    _seed_directory_user(dsql, "u-any", "pmx1@example.internal", "active")
    _seed_directory_user(dsql, "u-underscore", "pm_1@example.internal", "active")
    _seed_directory_user(dsql, "u-backslash", "pm\\1@example.internal", "active")
    deps.set_vp_client(GroupPolicyClient())
    as_caller(ADMIN)

    def ids_for(term: str) -> list[str]:
        result = handler(
            _user_event(query=urlencode({"search": term})), FakeLambdaContext()
        )
        assert result["statusCode"] == 200, term
        return [item["id"] for item in json.loads(result["body"])]

    assert ids_for("pm%1@") == ["u-pct"]
    assert ids_for("pm_1@") == ["u-underscore"]
    assert ids_for("pm\\1@") == ["u-backslash"]
    # A bare wildcard is literal: it matches only the email containing that
    # character, never every active user.
    assert ids_for("%") == ["u-pct"]
    assert ids_for("_") == ["u-underscore"]


def test_search_directory__paging_fields_and_headers(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """Paging applies to the ordered matching page with TMF630 headers, and
    ``fields=`` keeps the required ``status`` property."""
    _seed_directory_user(dsql, "u-a", "match-a@example.internal", "active")
    _seed_directory_user(dsql, "u-b", "match-b@example.internal", "active")
    _seed_directory_user(dsql, "u-c", "match-c@example.internal", "active")
    deps.set_vp_client(GroupPolicyClient())
    as_caller(ADMIN)

    page = handler(
        _user_event(query=urlencode({"search": "match-", "limit": "1", "offset": "1"})),
        FakeLambdaContext(),
    )
    assert page["statusCode"] == 200
    assert page["headers"]["x-total-count"] == "3"
    assert page["headers"]["x-result-count"] == "1"
    items = json.loads(page["body"])
    assert [item["id"] for item in items] == ["u-b"]

    projected = handler(
        _user_event(query=urlencode({"search": "match-a", "fields": "email"})),
        FakeLambdaContext(),
    )
    assert projected["statusCode"] == 200
    body = json.loads(projected["body"])
    assert len(body) == 1
    assert set(body[0]) == {"id", "href", "@type", "email", "status"}

    invalid_limit = handler(
        _user_event(query=urlencode({"search": "match-", "limit": "0"})),
        FakeLambdaContext(),
    )
    assert invalid_limit["statusCode"] == 400
    assert json.loads(invalid_limit["body"])["reason"] == "InvalidInput"


def test_search_directory__policy_outage_is_503_with_unavailable_audit(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """A policy-service outage fails closed: 503 ``PolicyServiceUnavailable``
    with one ``request.unavailable`` audit row targeting ``UserDirectory`` and
    no user data."""
    dsql.seed_user_group("Connectivity PMs", admins=[GROUP_ADMIN.subject])
    _seed_directory_user(dsql, "pm-1", "pm-1@example.internal", "active")
    deps.set_vp_client(GroupPolicyClient(outage=True))
    as_caller(GROUP_ADMIN)
    result = handler(
        _user_event(query=urlencode({"search": "pm-"})), FakeLambdaContext()
    )
    assert result["statusCode"] == 503
    body = json.loads(result["body"])
    assert body["reason"] == "PolicyServiceUnavailable"
    assert "email" not in result["body"]
    assert "x-total-count" not in result["headers"]
    assert dsql.sql_for("lower(email)") == []
    audits = _audit_rows(dsql)
    assert len(audits) == 1
    assert audits[0]["action"] == "request.unavailable"
    assert audits[0]["target"] == "UserDirectory"
    assert audits[0]["outcome"] == "failed"


def test_search_directory__absent_search_keeps_delivered_admin_only_list(
    dsql: FakeDSQL, as_caller: Any
) -> None:
    """With ``search`` absent the delivered ``manageIdentity`` admin-only list
    and query are unchanged (including users without an email)."""
    _seed_directory_user(dsql, "pm-1", "pm-1@example.internal", "active")
    _seed_directory_user(dsql, "pm-2", "pm-2@example.internal", "disabled")
    _seed_directory_user(dsql, "pm-noemail", None, "active")
    deps.set_vp_client(GroupPolicyClient())
    as_caller(ADMIN)
    result = handler(_user_event(), FakeLambdaContext())
    assert result["statusCode"] == 200
    items = json.loads(result["body"])
    assert sorted(item["id"] for item in items) == [
        "pm-1",
        "pm-2",
        "pm-noemail",
    ]
    assert result["headers"]["x-total-count"] == "3"
    assert result["headers"]["x-result-count"] == "3"
    calls = _policy_calls()
    assert len(calls) == 1
    assert calls[0]["action"]["actionId"] == "manageIdentity"
    assert calls[0]["resource"]["entityType"] == "IdentityResource"
    assert "administeredGroups" not in calls[0]["context"]
    assert dsql.sql_for("identity_user_group_admin") == []
    assert dsql.sql_for("lower(email)") == []
