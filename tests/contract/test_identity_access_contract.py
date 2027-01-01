"""Contract test: the identity-access API vs contracts/openapi/identity-access.yaml.

Task 7.1 of add-identity-access. Schemathesis drives the real
``identity_access.router.handler`` (via the WSGI adapter in
``identity_wsgi.py``) with generated requests and validates every response
against the OpenAPI contract: status-code conformance, content type, TMF
``Error`` bodies, resource schemas, ``Idempotency-Key`` / paging / ``fields=``
conventions.

The harness runs a **healthy admin** configuration (see ``identity_wsgi.py``):
a verified admin caller is injected in place of JWT verification and the
policy client always returns ``ALLOW``. The paths that are therefore
**unreachable in this harness** — and covered by the unit suites instead —
are:

- **401** (tampered / expired / wrong-audience / ID-token): the harness
  answers a *missing* bearer token with the TMF 401 ``MissingToken`` (the
  deployed behaviour, exercised here), but the token's content is not
  verified. ``packages/py-common/tests/test_auth.py``
  (``test_tampered_signature_is_rejected``, ``test_expired_token_is_rejected``,
  ``test_id_token_is_rejected``, ``test_wrong_audience_is_rejected``, …) and
  ``test_handler.py``
  (``test_protected_handler_rejects_missing_token_with_tmf_401``) cover the
  rest;
- **403** (policy deny): ``packages/py-common/tests/test_policy.py``
  (``test_explicit_deny_raises_403_and_writes_denied_audit``) and the handler
  unit tests (``test_create_role_non_admin_403``,
  ``test_pm_unassigned_item_403_with_no_item_data``, …);
- **503** (policy service unavailable, fail closed): ``test_policy.py``
  (``test_vp_error_fails_closed_503_with_failed_audit``,
  ``test_force_fail_toggle_fails_closed_without_calling_vp``).

The 500 path is reachable only through contained unexpected failures; the
handler's error mapping is covered by ``packages/py-common/tests/
test_handler.py`` (``test_unmapped_exception_contained_500``,
``test_500_matches_tmf_error_shape``).

Run (from the repository root; schemathesis is provided ephemerally so the
committed lockfiles stay untouched)::

    uv run --with schemathesis pytest tests/contract -q

After the dev deployment (task 9.2) the same contract can be exercised
against the deployed endpoint::

    uv run --with schemathesis schemathesis run contracts/openapi/identity-access.yaml \
        --url "$(node -e 'const o=require("./infra/cdk-outputs.dev.json");console.log(o["Galaxy-dev-IdentityAccess"]["IdentityAccessApiUrl"])')" \
        --checks all --header "Authorization=Bearer $TOKEN"
"""

from __future__ import annotations

import pytest

schemathesis = pytest.importorskip(
    "schemathesis",
    reason="contract tests need schemathesis: uv run --with schemathesis pytest tests/contract",
)

from hypothesis import settings as _hypothesis_settings
from identity_wsgi import (
    GROUP_ADMIN_CALLER,
    PLAIN_USER_CALLER,
    app,
    call,
    caller_injection,
    reset_harness,
    set_caller,
    set_policy,
    table_rows,
)
from schemathesis.pytest import parametrize
from schemathesis.specs.openapi.checks import (
    ignored_auth,
    positive_data_acceptance,
    unsupported_method,
)

# test-4 — deterministic case generation. Schemathesis drives hypothesis; with
# a random seed the generated cases (and therefore which checks fire) change on
# every run, which made the suite a flaky gate. derandomize derives the seed
# from the test id, database=None stops replaying stale stored examples, and
# deadline=None keeps slow generated cases from tripping hypothesis's timer.
_hypothesis_settings.register_profile(
    "galaxy-contract",
    derandomize=True,
    database=None,
    deadline=None,
)
_hypothesis_settings.load_profile("galaxy-contract")


def _clear_idempotency_table() -> None:
    """Empty the moto-backed idempotency table between tests (test-4).

    The idempotency gateway keys its records on the ``Idempotency-Key`` value
    alone. Without this reset a key generated for one operation can replay
    another operation's stored response (e.g. a PATCH surfacing a prior POST's
    201), so one operation's result leaks into another's.
    """
    import os

    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    table = os.environ.get("IDEMPOTENCY_TABLE_NAME", "galaxy-idempotency-contract")
    # delete_item requires only the key-schema attributes, not the whole scanned
    # item (passing the full item raises ValidationException: key does not match
    # the schema). Read the key schema once and project each item onto it.
    desc = client.describe_table(TableName=table)["Table"]
    key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
    start_key: dict | None = None
    while True:
        resp = client.scan(
            TableName=table, **({"ExclusiveStartKey": start_key} if start_key else {})
        )
        for item in resp.get("Items", []):
            client.delete_item(TableName=table, Key={a: item[a] for a in key_attrs})
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            break


@pytest.fixture(autouse=True)
def _isolate_operation_state() -> None:
    """Fresh DSQL/Cognito + an empty idempotency table before every test (test-4).

    Each parametrized test is one operation; giving it a clean inventory and an
    empty idempotency store removes the cross-operation state that made the
    suite's failures depend on run order.
    """
    reset_harness()
    _clear_idempotency_table()


@pytest.fixture(autouse=True)
def _identity_caller_injection() -> object:
    """Keep the identity-access caller injection active for every test.

    Other contract harnesses replace ``galaxy_common.handler.authenticate``
    process-wide at import (the last-imported harness wins), so a combined
    contract run would otherwise inject another component's caller and turn
    the explicit admin shape tests into 403s. The harness context manager
    re-applies the identity-access fake and restores the previous one
    afterwards (m-0200 pattern).
    """
    with caller_injection():
        yield


#: True only while this module's moto-backed idempotency table is active. The
#: ``before_call`` hook below is registered globally (Schemathesis hooks are
#: process-wide), so it also fires for the health contract test, which has no
#: moto mock and no idempotency table; the flag keeps the hook a no-op there
#: instead of letting boto3 reach real AWS.
_moto_idempotency_active = False


@schemathesis.hook
def before_call(ctx: object, case: object, **_kwargs: object) -> None:
    """Empty the idempotency store before every generated case (test-4).

    The function-scoped fixture above resets state once per *operation*, but
    Schemathesis drives Hypothesis, which runs many generated cases inside that
    one test. A negative case derived from a positive one inherits its
    ``Idempotency-Key``; without a per-case reset the gateway replays the stored
    201 for the invalid body, tripping ST201 even though the handler correctly
    rejects it (verified by ``services/identity-access/tests/test_roles.py``).
    Clearing the store per case makes every generated case evaluate
    independently, which is what a conformance suite needs — idempotency replay
    semantics are covered by the unit tests, not here.

    Gated on ``_moto_idempotency_active``: the hook is global, so it also fires
    for the health contract test, which has no moto mock; clearing there would
    make boto3 call real AWS.
    """
    if not _moto_idempotency_active:
        return
    _clear_idempotency_table()


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_table() -> None:
    """A moto-backed DynamoDB idempotency table for the whole module.

    Every command operation carries the contract-required ``Idempotency-Key``
    header, so the idempotency gateway persists its records here (the same
    pattern as ``services/identity-access/tests/conftest.py``'s
    ``moto_table`` fixture).
    """
    import boto3
    from moto import mock_aws

    global _moto_idempotency_active
    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName="galaxy-idempotency-contract",
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        _moto_idempotency_active = True
        try:
            yield
        finally:
            _moto_idempotency_active = False


# The harness serves the contract at /openapi.json (see identity_wsgi.py);
# from_wsgi loads the spec through the app itself.
schema = schemathesis.openapi.from_wsgi("/openapi.json", app)


@parametrize(identity=schema)
def test_identity_access_api_conforms_to_contract(case) -> None:
    """Every generated request must answer per the contract.

    Schemathesis validates status-code conformance, content type, the TMF
    ``Error`` schema on failure responses, and the resource schemas
    (``Role``, ``UserRole``, ``User``, ``CustomerAssignment``, ``AuditEntry``,
    ``DemoCustomer``, ``DemoCustomerRecord``) on success responses.

    ``unsupported_method`` is excluded: it enforces the RFC convention
    (405 + ``Allow`` header) for undeclared methods, but this platform's
    method gating lives at the router, which answers a TMF-shaped 404 for
    undeclared methods on a known route family (asserted in
    ``services/identity-access/tests/test_router.py``).

    ``ignored_auth`` is excluded: it flags an API that answers 200 to an
    obviously invalid generated token. The harness injects a verified caller
    and deliberately does not verify the token's content (JWT verification is
    proven in ``packages/py-common/tests/test_auth.py``); a *missing* bearer
    token is still answered with the TMF 401 ``MissingToken`` (the deployed
    behaviour), so the negative-auth path is exercised — only the
    "accepts a garbage token" heuristic is unreachable here by design.

    ``positive_data_acceptance`` (the ST202 / ``RejectedPositiveData`` check) is
    excluded for the three create operations whose bodies reference resources that
    must already exist — ``POST /userRole`` (role, user), ``POST
    /customerAssignment`` (user, customer) and ``POST /programAssignment``
    (program manager, project manager). Its premise — every schema-valid
    request is accepted — does not hold there: Schemathesis generates references
    that are schema-valid but absent from the seeded inventory, and the handlers
    correctly reject them (a TMF 400 for an unknown customer/role;
    ``assignments.py``: "unknown -> 400, no assignment created"). The
    referential-integrity validation is covered by unit tests
    (``services/identity-access/tests/test_user_roles.py`` and
    ``test_assignments.py``); the contract test cannot generate references that
    resolve, so this check is not applicable to those operations. ``createRole``
    carries no references and is not excluded.
    """
    excluded_checks = [unsupported_method, ignored_auth]
    if case.method == "POST" and case.operation.path in {
        "/userRole",
        "/customerAssignment",
        "/programAssignment",
        # add-user-groups: create bodies reference existing active users and
        # known demo customers; the handler correctly answers 400 for
        # references absent from the seeded inventory (spec 'Invalid group
        # payload is refused' / 'Group admin adds an unknown user or an
        # existing member').
        "/userGroup",
        "/userGroupMember",
    }:
        excluded_checks.append(positive_data_acceptance)
    case.call_and_validate(excluded_checks=excluded_checks)


# ===========================================================================
# Explicit shape tests — programAssignment supervision resource (task 5.1 /
# 12.2: identity-access 1.2.0).
# ===========================================================================


def _assert_tmf_error(result: object, status: int) -> None:
    assert result.status == status, (
        f"expected {status}, got {result.status}: {result.body}"
    )
    assert isinstance(result.body, dict)
    assert result.body.get("code"), "TMF Error.code must be non-empty"
    assert result.body.get("reason"), "TMF Error.reason must be non-empty"


def _create_body(pgm: str = "pgm-contract-sub", pm: str = "pm-contract-sub") -> dict:
    return {
        "programManager": {"id": pgm},
        "projectManager": {"id": pm},
    }


def test_program_assignment_create_replay_list_get_delete() -> None:
    """Spec: 'Admin assigns a project manager to a program manager' +
    'Duplicate supervision assignment is idempotent': a 201 TMF resource
    body with Location; the same Idempotency-Key replays the original result
    with exactly one row and one audit entry; list/get page with TMF630
    headers; delete is 204 and the resource then 404."""
    body = _create_body()
    created = call(
        "POST",
        "/programAssignment",
        headers={"Idempotency-Key": "key-pgm-1"},
        json_body=body,
    )
    assert created.status == 201, created.body
    assert created.body["@type"] == "ProgramAssignment"
    assert created.body["programManager"]["id"] == "pgm-contract-sub"
    assert created.body["projectManager"]["id"] == "pm-contract-sub"
    assert created.body["href"].startswith(
        "/tmf-api/identityAccessManagement/v1/programAssignment/"
    )
    assert created.headers["location"] == created.body["href"]
    assert created.body.get("assignedAt")
    assignment_id = created.body["id"]

    # Duplicate submission with the same key → same status and body, one row.
    replay = call(
        "POST",
        "/programAssignment",
        headers={"Idempotency-Key": "key-pgm-1"},
        json_body=body,
    )
    assert replay.status == 201
    assert replay.body == created.body
    assert len(table_rows("identity_program_assignment")) == 1
    audits = [
        row
        for row in table_rows("identity_audit_entry")
        if row.get("action") == "programAssignment.create"
    ]
    assert len(audits) == 1

    listed = call("GET", "/programAssignment")
    assert listed.status == 200
    assert listed.headers["x-total-count"] == "1"
    assert listed.headers["x-result-count"] == "1"
    assert [item["id"] for item in listed.body] == [assignment_id]

    filtered = call("GET", "/programAssignment?programManager=pgm-contract-sub")
    assert filtered.status == 200
    assert len(filtered.body) == 1
    assert call("GET", "/programAssignment?projectManager=pm-contract-sub").body
    assert call("GET", "/programAssignment?projectManager=someone-else").body == []

    fetched = call("GET", f"/programAssignment/{assignment_id}")
    assert fetched.status == 200
    assert fetched.body["id"] == assignment_id

    deleted = call(
        "DELETE",
        f"/programAssignment/{assignment_id}",
        headers={"Idempotency-Key": "key-pgm-delete-1"},
    )
    assert deleted.status == 204
    assert deleted.body is None
    assert table_rows("identity_program_assignment") == []

    gone = call("GET", f"/programAssignment/{assignment_id}")
    _assert_tmf_error(gone, 404)


def test_program_assignment_duplicate_pair_new_key_is_409() -> None:
    """A second supervision of the same (programManager, projectManager) pair
    with a different Idempotency-Key is refused with a TMF 409 Conflict and
    creates no second row (the unique-pair invariant)."""
    assert (
        call(
            "POST",
            "/programAssignment",
            headers={"Idempotency-Key": "key-pgm-dup-1"},
            json_body=_create_body(),
        ).status
        == 201
    )
    duplicate = call(
        "POST",
        "/programAssignment",
        headers={"Idempotency-Key": "key-pgm-dup-2"},
        json_body=_create_body(),
    )
    _assert_tmf_error(duplicate, 409)
    assert duplicate.body["reason"] == "Conflict"
    assert len(table_rows("identity_program_assignment")) == 1


def test_program_assignment_invalid_targets_are_400_no_assignment() -> None:
    """Both sides are validated: an unknown program manager, an unknown
    project manager, or a project manager not holding the
    customerProjectManager role is a TMF 400 and no assignment is stored."""
    unknown_pgm = call(
        "POST",
        "/programAssignment",
        headers={"Idempotency-Key": "key-pgm-unknown-1"},
        json_body=_create_body(pgm="no-such-user"),
    )
    _assert_tmf_error(unknown_pgm, 400)

    no_role_pm = call(
        "POST",
        "/programAssignment",
        headers={"Idempotency-Key": "key-pgm-unknown-2"},
        json_body=_create_body(pm="admin-contract-sub"),
    )
    _assert_tmf_error(no_role_pm, 400)

    unknown_pm = call(
        "POST",
        "/programAssignment",
        headers={"Idempotency-Key": "key-pgm-unknown-3"},
        json_body=_create_body(pm="no-such-pm"),
    )
    _assert_tmf_error(unknown_pm, 400)

    assert table_rows("identity_program_assignment") == []
    assert [
        row
        for row in table_rows("identity_audit_entry")
        if row.get("action") == "programAssignment.create"
    ] == []


def test_program_assignment_commands_require_idempotency_key_and_auth() -> None:
    """POST/DELETE require Idempotency-Key (400 MissingIdempotencyKey) and
    every operation requires a bearer token (401 MissingToken) — no data is
    disclosed and nothing is created."""
    missing_key = call("POST", "/programAssignment", json_body=_create_body())
    _assert_tmf_error(missing_key, 400)
    assert missing_key.body["reason"] == "MissingIdempotencyKey"

    missing_delete_key = call(
        "DELETE", "/programAssignment/00000000-0000-4000-8000-000000000001"
    )
    _assert_tmf_error(missing_delete_key, 400)
    assert missing_delete_key.body["reason"] == "MissingIdempotencyKey"

    for method, path, body in (
        ("GET", "/programAssignment", None),
        ("POST", "/programAssignment", _create_body()),
        ("GET", "/programAssignment/00000000-0000-4000-8000-000000000001", None),
        (
            "DELETE",
            "/programAssignment/00000000-0000-4000-8000-000000000001",
            None,
        ),
    ):
        unauth = call(
            method,
            path,
            headers={"Authorization": None, "Idempotency-Key": "key-unauth"},
            json_body=body,
        )
        _assert_tmf_error(unauth, 401)
        assert unauth.body["reason"] == "MissingToken"
    assert table_rows("identity_program_assignment") == []


def test_program_assignment_policy_deny_403_and_unavailable_503() -> None:
    """The contract's 403 Forbidden and 503 PolicyServiceUnavailable shapes
    through the real router (the fail-closed decision paths)."""
    set_policy(decision="EXPLICIT_DENY")
    denied = call(
        "POST",
        "/programAssignment",
        headers={"Idempotency-Key": "key-pgm-deny-1"},
        json_body=_create_body(),
    )
    _assert_tmf_error(denied, 403)
    assert "req" not in str(denied.body).lower() or "assignedAt" not in denied.body
    assert table_rows("identity_program_assignment") == []

    reset_harness()
    set_policy(raises=RuntimeError("VP timeout"))
    failed = call("GET", "/programAssignment")
    _assert_tmf_error(failed, 503)
    assert failed.body["reason"] == "PolicyServiceUnavailable"
    assert not isinstance(failed.body, list)


def test_program_assignment_unknown_and_malformed_ids_404() -> None:
    """A malformed or unknown assignment id answers a TMF 404 naming the
    missing resource — no lookup is performed on a malformed id."""
    malformed = call("GET", "/programAssignment/not-a-uuid")
    _assert_tmf_error(malformed, 404)

    unknown = call("GET", "/programAssignment/00000000-0000-4000-8000-000000000001")
    _assert_tmf_error(unknown, 404)

    delete_unknown = call(
        "DELETE",
        "/programAssignment/00000000-0000-4000-8000-000000000001",
        headers={"Idempotency-Key": "key-pgm-del-unknown"},
    )
    _assert_tmf_error(delete_unknown, 404)


# ===========================================================================
# Explicit shape tests — GET /user?search= (add-user-groups identity-access
# 1.3.0, task 8.2)
# ===========================================================================


def test_user_search_validation_and_status_interaction() -> None:
    """Spec scenarios: 'Group admin searches users to pick members' /
    'A caller with neither admin nor group-admin authority cannot search users'
    / 'Admin searches every user' — contract 1.3.0 GET /user?search=:
    blank, whitespace and >100-character terms are 400 InvalidInput; the admin
    matches active and disabled users by email substring; search combines with
    status by AND; a non-admin sees active users only (status=disabled is 200
    empty); a caller with neither authority is 403; search absent keeps the
    delivered admin-only list unchanged."""
    users = "/user"
    with caller_injection():
        # Validation before any policy call.
        for term in ("", "   ", "x" * 101):
            bad = call("GET", f"{users}?search={term}")
            _assert_tmf_error(bad, 400)
            assert bad.body["reason"] == "InvalidInput"

        # Admin search by email substring: disabled users are included.
        disabled = call("GET", f"{users}?search=disabled@")
        assert disabled.status == 200, disabled.body
        assert [item["id"] for item in disabled.body] == ["disabled-contract-sub"]
        assert disabled.headers["x-total-count"] == "1"
        assert disabled.headers["x-result-count"] == "1"

        # search + status combines by AND for an admin.
        active = call("GET", f"{users}?search=@example.com&status=active")
        assert active.status == 200
        assert "disabled-contract-sub" not in [item["id"] for item in active.body]
        assert active.headers["x-total-count"] == str(len(active.body))
        disabled_only = call("GET", f"{users}?search=@example.com&status=disabled")
        assert [item["id"] for item in disabled_only.body] == ["disabled-contract-sub"]

        # Group admin: active users only; status=disabled → 200 empty.
        call(
            "POST",
            "/userGroup",
            headers={"Idempotency-Key": "key-search-group"},
            json_body={
                "name": "Connectivity PMs",
                "administrators": [{"id": "group-admin-contract-sub"}],
            },
        )
        set_caller(GROUP_ADMIN_CALLER)
        group_admin = call("GET", f"{users}?search=pm")
        assert group_admin.status == 200, group_admin.body
        assert {item["id"] for item in group_admin.body} == {
            "pm-contract-sub",
            "pm-two-contract-sub",
        }
        assert all("roles" not in item for item in group_admin.body)
        empty_disabled = call("GET", f"{users}?search=pm&status=disabled")
        assert empty_disabled.status == 200
        assert empty_disabled.body == []

        # Neither authority → 403.
        set_caller(PLAIN_USER_CALLER)
        _assert_tmf_error(call("GET", f"{users}?search=pm"), 403)

        # search absent keeps the delivered admin-only list (non-admin 403).
        reset_harness()
        set_caller(PLAIN_USER_CALLER)
        _assert_tmf_error(call("GET", users), 403)
        reset_harness()
        delivered = call("GET", users)
        assert delivered.status == 200
        assert delivered.headers["x-total-count"] == "7"
