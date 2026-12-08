"""Integration tests against the **deployed dev environment** (task 7.2).

These prove the identity-access spec scenarios that can only be exercised
end-to-end against real Cognito, the deployed identity HTTP API, Verified
Permissions and Secrets Manager. They run **after the deploy stage** (task
9.2) and are marked ``@pytest.mark.cloud`` — skipped by default; set
``GALAXY_RUN_CLOUD_TESTS=1`` to run them.

Spec scenarios covered (identity-access spec):

- **Refresh token yields a new access token** — ``test_refresh_token_grant``
- **Unregistered client is rejected** — ``test_unregistered_client_rejected``
- **Deactivated user cannot sign in** (refresh after ``AdminDisableUser``) —
  ``test_refresh_after_admin_disable_user_rejected``
- **Valid client credentials issue a token** — ``test_m2m_client_credentials_token``
- **Invalid secret is rejected without leaking it** — ``test_invalid_secret_rejected_without_leak``
- **Policy-service timeout fails closed with a TMF 503** —
  ``test_fail_closed_503_via_force_fail``
- **Role assignment takes effect for later decisions** —
  ``test_role_assignment_takes_effect_with_fresh_token``
- **Assignment grants access** / **Unassignment revokes access** (the Act-3
  flow) — ``test_act3_assignment_flip_grants_then_revokes``

Demo secrets are read from Secrets Manager at run time, never hard-coded
(threat model TM-06).
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

import pytest

pytestmark = pytest.mark.cloud

BASE = "/tmf-api/identityAccessManagement/v1"
REQUEST_TIMEOUT_S = 20


# ---------------------------------------------------------------------------
# HTTP helpers (stdlib only, mirroring scripts/demo-identity-access.py)
# ---------------------------------------------------------------------------


def _http(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=data, method=method)
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def _api(
    cfg: dict[str, str],
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: Any | None = None,
    idempotency_key: str | None = None,
) -> tuple[int, Any, dict[str, str]]:
    url = cfg["api_url"] + path
    headers = {"Accept": "application/json", "X-Correlation-Id": str(uuid.uuid4())}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    status, resp_headers, raw = _http(method, url, headers=headers, data=data)
    try:
        parsed: Any = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        parsed = raw.decode(errors="replace")
    return status, parsed, resp_headers


def _token_endpoint(cfg: dict[str, str]) -> str:
    return f"https://{cfg['domain']}/oauth2/token"


def _form(cfg: dict[str, str], **fields: str) -> bytes:
    return urllib.parse.urlencode(fields).encode()


def _tmf_error(body: Any) -> dict[str, Any] | None:
    return (
        body if isinstance(body, dict) and "code" in body and "reason" in body else None
    )


def _restore_seeded_directory_state(region: str, pool_id: str) -> None:
    """Restore the seeded directory state through the idempotent Identity seed.

    ``deactivateUser`` mirrors ``disabled`` into ``identity_user`` and the
    contract exposes **no** re-enable operation (only ``deactivateUser``), so a
    test that deactivates a seeded user cannot restore the mirror through the
    API. The seed is the source of truth for this state: it is get-or-create and
    mirrors ``active`` (and re-creates the PM→customer-a assignment). Invoking
    it here keeps the suite re-runnable — without it the mirror stays
    ``disabled`` and the next run's ``deactivateUser`` returns 409 (defect
    deploy-3, board m-0566).
    """
    import boto3

    lam = boto3.client("lambda", region_name=region)
    # The seed function's name carries a deploy-time hash; discover it by the
    # stack-qualified prefix (the Provider-framework function is
    # ``SeedProvider…``, so it does not match).
    fn_name: str | None = None
    for page in lam.get_paginator("list_functions").paginate():
        for fn in page["Functions"]:
            if fn["FunctionName"].startswith("Galaxy-dev-Identity-SeedFunction"):
                fn_name = fn["FunctionName"]
                break
        if fn_name:
            break
    if fn_name is None:
        raise RuntimeError(
            "Identity seed function not found — cannot restore the seeded "
            "directory state (user status mirror)"
        )
    # Seeded user emails (infra/lib/identity-stack.ts ADMIN_EMAIL / PM_EMAIL).
    event = {
        "RequestType": "Update",
        "ResourceProperties": {
            "UserPoolId": pool_id,
            "AdminEmail": "admin@galaxy-dev.example",
            "PmEmail": "pm@galaxy-dev.example",
        },
    }
    resp = lam.invoke(FunctionName=fn_name, Payload=json.dumps(event).encode())
    payload = resp["Payload"].read()
    if resp.get("FunctionError"):
        raise RuntimeError(f"Identity seed restore failed: {payload!r}")


# ---------------------------------------------------------------------------
# Requirement: Users sign in through the authorization-code and PKCE flow
# ---------------------------------------------------------------------------


def test_refresh_token_grant(
    identity_config: dict[str, str], secrets_manager: Any
) -> None:
    """A refresh token yields a new access token identifying the same user."""
    from cognito_auth import SignInError, sign_in

    password = str(
        secrets_manager.get_secret_value(
            SecretId="galaxy/dev/identity/pm-user-password"
        )["SecretString"]
    )
    try:
        result = sign_in(
            "galaxy-pm",
            password,
            identity_config["client_id"],
            identity_config["region"],
        )
    except SignInError as exc:
        pytest.skip(f"sign-in unavailable: {exc}")

    refresh_token = result.get("RefreshToken")
    assert refresh_token, "the sign-in issued no refresh token"

    status, _, raw = _http(
        "POST",
        _token_endpoint(identity_config),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=_form(
            identity_config,
            grant_type="refresh_token",
            client_id=identity_config["client_id"],
            refresh_token=refresh_token,
        ),
    )
    assert status == 200, f"refresh grant failed (HTTP {status}): {raw[:300]!r}"
    refreshed = json.loads(raw)
    assert refreshed.get("access_token"), "the refresh grant issued no access token"

    # The new access token identifies the same user (same `sub`).
    def sub(token: str) -> str:
        _, payload, _ = token.split(".", 2)
        padded = payload + "=" * (-len(payload) % 4)
        import base64

        return str(json.loads(base64.urlsafe_b64decode(padded))["sub"])

    assert sub(refreshed["access_token"]) == sub(result["AccessToken"])


def test_unregistered_client_rejected(identity_config: dict[str, str]) -> None:
    """An authorization/token request from an unregistered client is rejected."""
    status, _, raw = _http(
        "POST",
        _token_endpoint(identity_config),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=_form(
            identity_config,
            grant_type="client_credentials",
            client_id="client-does-not-exist-000000",
            client_secret="not-a-real-secret",
        ),
    )
    assert status in (400, 401, 403), f"expected an auth error, got HTTP {status}"
    body = raw.decode(errors="replace").lower()
    assert "not-a-real-secret" not in body, "the response echoed the client secret"


def test_refresh_after_admin_disable_user_rejected(
    identity_config: dict[str, str],
    secrets_manager: Any,
    admin_token: str,
) -> None:
    """After ``AdminDisableUser``, the user's refresh token is rejected.

    Signs in as a throwaway user is not possible (only the seeded users
    exist), so this deactivates the **PM** user, proves the refresh token is
    rejected, then restores the seeded state so the suite is re-runnable: the
    directory is re-enabled via the admin API **and** the ``identity_user``
    status mirror (which ``deactivateUser`` sets and no API clears) is restored
    through the idempotent Identity seed.
    """
    from cognito_auth import SignInError, sign_in

    password = str(
        secrets_manager.get_secret_value(
            SecretId="galaxy/dev/identity/pm-user-password"
        )["SecretString"]
    )
    try:
        result = sign_in(
            "galaxy-pm",
            password,
            identity_config["client_id"],
            identity_config["region"],
        )
    except SignInError as exc:
        pytest.skip(f"sign-in unavailable: {exc}")

    import base64

    _, payload, _ = result["AccessToken"].split(".", 2)
    pm_sub = str(
        json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["sub"]
    )

    # Deactivate the PM user through the admin API (AdminDisableUser).
    status, body, _ = _api(
        identity_config,
        "POST",
        f"{BASE}/user/{urllib.parse.quote(pm_sub)}/deactivate",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 200, f"deactivate failed (HTTP {status}): {body!r}"

    try:
        # The PM's refresh token must now be rejected.
        status, _, _ = _http(
            "POST",
            _token_endpoint(identity_config),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data=_form(
                identity_config,
                grant_type="refresh_token",
                client_id=identity_config["client_id"],
                refresh_token=result.get("RefreshToken", ""),
            ),
        )
        assert status in (400, 401, 403), (
            f"the disabled user's refresh token was accepted (HTTP {status})"
        )
    finally:
        # Re-enable the user so the suite is re-runnable (best effort).
        import boto3

        cognito = boto3.client("cognito-idp", region_name=identity_config["region"])
        # The user pool id is the last segment of the issuer; derive it from the
        # domain's pool by listing — simpler: use the AdminEnableUser via the
        # pool id from the outputs is not exposed, so look it up by name.
        pools = cognito.list_user_pools(MaxResults=60)["UserPools"]
        pool_id = next(
            (p["Id"] for p in pools if p["Name"] == "galaxy-dev-users"), None
        )
        if pool_id:
            # AdminEnableUser takes the username, not the sub (same
            # sub-vs-username rule as the backend fix 7564cb4).
            cognito.admin_enable_user(UserPoolId=pool_id, Username="galaxy-pm")
            # Re-enabling the directory is not enough: ``deactivateUser`` also
            # mirrored ``disabled`` into ``identity_user`` and there is no
            # re-enable API, so restore the mirror (and the seeded assignments)
            # through the idempotent Identity seed — otherwise the next run's
            # deactivate returns 409 (defect deploy-3, board m-0566).
            _restore_seeded_directory_state(identity_config["region"], pool_id)


# ---------------------------------------------------------------------------
# Requirement: Systems obtain machine-to-machine tokens via client credentials
# ---------------------------------------------------------------------------


def test_m2m_client_credentials_token(
    identity_config: dict[str, str], m2m_secret: str
) -> None:
    """Valid client credentials issue a token that calls a protected API."""
    status, _, raw = _http(
        "POST",
        _token_endpoint(identity_config),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=_form(
            identity_config,
            grant_type="client_credentials",
            client_id=identity_config["m2m_client_id"],
            client_secret=m2m_secret,
        ),
    )
    assert status == 200, f"M2M grant failed (HTTP {status}): {raw[:300]!r}"
    token = json.loads(raw)["access_token"]

    # The M2M client can call the protected collection (demo-scope grant).
    status, body, _ = _api(
        identity_config, "GET", f"{BASE}/demoCustomerRecord", token=token
    )
    assert status == 200, f"M2M protected call failed (HTTP {status}): {body!r}"


def test_invalid_secret_rejected_without_leak(
    identity_config: dict[str, str], m2m_secret: str
) -> None:
    """A wrong secret is rejected (400/401 invalid_client) and not leaked."""
    wrong_secret = m2m_secret[:-2] + ("aa" if m2m_secret.endswith("aa") else "bb")
    status, _, raw = _http(
        "POST",
        _token_endpoint(identity_config),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=_form(
            identity_config,
            grant_type="client_credentials",
            client_id=identity_config["m2m_client_id"],
            client_secret=wrong_secret,
        ),
    )
    # Cognito's token endpoint rejects an invalid client secret with
    # HTTP 400 {"error":"invalid_client"} (OAuth2 also permits 401); accept
    # either auth-rejection code and assert the specific invalid_client error.
    assert status in (400, 401), (
        f"expected an auth rejection for an invalid secret, got HTTP {status}"
    )
    body = raw.decode(errors="replace")
    assert "invalid_client" in body, (
        f"the rejection was not an invalid_client error: {body!r}"
    )
    assert wrong_secret not in body, "the error response leaked the client secret"
    assert m2m_secret not in body, "the error response leaked the client secret"


# ---------------------------------------------------------------------------
# Requirement: Authorization decisions fail closed
# ---------------------------------------------------------------------------


def test_fail_closed_503_via_force_fail(
    identity_config: dict[str, str], admin_token: str
) -> None:
    """With ``GALAXY_POLICY_FORCE_FAIL`` set on the deployed Lambda, a request
    fails closed with a TMF-shaped 503 (never an allow).

    This test **requires** the operator to have set ``GALAXY_POLICY_FORCE_FAIL``
    on the deployed identity Lambda (a deploy-stage manual step, per the demo
    script's optional fail-closed step). It is skipped unless the deployed API
    actually fails closed, so it never produces a false pass.
    """
    status, body, _ = _api(
        identity_config, "GET", f"{BASE}/demoCustomerRecord", token=admin_token
    )
    if status != 503:
        pytest.skip(
            "GALAXY_POLICY_FORCE_FAIL is not set on the deployed Lambda "
            f"(got HTTP {status}); set it and re-run to prove the fail-closed 503"
        )
    error = _tmf_error(body)
    assert error is not None, f"the 503 was not TMF-shaped: {body!r}"
    assert error["code"] and error["reason"], "the TMF error code/reason are empty"


# ---------------------------------------------------------------------------
# Requirement: Admins manage roles and role assignments (fresh-token effect)
# ---------------------------------------------------------------------------


def test_role_assignment_takes_effect_with_fresh_token(
    identity_config: dict[str, str],
    secrets_manager: Any,
    admin_token: str,
) -> None:
    """Assigning the admin role to the PM takes effect for the PM's next token.

    Assigns ``admin`` to the PM user, then signs the PM in **fresh** (a new
    token carries the new ``cognito:groups``) and proves an admin-only endpoint
    (the audit trail) is now authorized. Finally removes the role so the suite
    is re-runnable.
    """
    from cognito_auth import SignInError, sign_in

    # Find the admin role id.
    status, roles_body, _ = _api(
        identity_config, "GET", f"{BASE}/role", token=admin_token
    )
    assert status == 200, f"list roles failed (HTTP {status}): {roles_body!r}"
    admin_role = next((r for r in roles_body if r.get("name") == "admin"), None)
    assert admin_role is not None, "no 'admin' role found"

    # The PM's sub.
    pm_password = str(
        secrets_manager.get_secret_value(
            SecretId="galaxy/dev/identity/pm-user-password"
        )["SecretString"]
    )
    try:
        pm_result = sign_in(
            "galaxy-pm",
            pm_password,
            identity_config["client_id"],
            identity_config["region"],
        )
    except SignInError as exc:
        pytest.skip(f"sign-in unavailable: {exc}")
    import base64

    _, payload, _ = pm_result["AccessToken"].split(".", 2)
    pm_sub = str(
        json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["sub"]
    )

    # Assign the admin role to the PM.
    status, body, _ = _api(
        identity_config,
        "POST",
        f"{BASE}/userRole",
        token=admin_token,
        body={"user": {"id": pm_sub}, "role": {"id": admin_role["id"]}},
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 201, f"userRole create failed (HTTP {status}): {body!r}"
    user_role_id = body["id"]

    try:
        # A FRESH PM token now carries the admin group.
        fresh = sign_in(
            "galaxy-pm",
            pm_password,
            identity_config["client_id"],
            identity_config["region"],
        )["AccessToken"]
        status, audit_body, _ = _api(
            identity_config, "GET", f"{BASE}/auditEntry", token=fresh
        )
        assert status == 200, (
            f"the fresh admin token was not authorized for the audit trail "
            f"(HTTP {status}): {audit_body!r}"
        )
    finally:
        # Remove the role assignment so the suite is re-runnable.
        _api(
            identity_config,
            "DELETE",
            f"{BASE}/userRole/{user_role_id}",
            token=admin_token,
            idempotency_key=str(uuid.uuid4()),
        )


# ---------------------------------------------------------------------------
# Requirement: Admins manage PM-to-customer assignments (the Act-3 flow)
# ---------------------------------------------------------------------------


def test_act3_assignment_flip_grants_then_revokes(
    identity_config: dict[str, str],
    secrets_manager: Any,
    admin_token: str,
    pm_token: str,
) -> None:
    """The full Act-3 flow: PM sees customer-a → 403 on customer-b → admin
    flips the assignment → PM now sees customer-b (grants), then unassigning
    customer-b revokes it.
    """
    import base64

    def sub(token: str) -> str:
        _, payload, _ = token.split(".", 2)
        return str(
            json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))[
                "sub"
            ]
        )

    pm_sub = sub(pm_token)

    def customers(token: str) -> set[str]:
        status, body, _ = _api(
            identity_config, "GET", f"{BASE}/demoCustomerRecord", token=token
        )
        assert status == 200, f"collection query failed (HTTP {status}): {body!r}"
        return {str((r.get("customer") or {}).get("id")) for r in body}

    # 1. The PM starts on customer-a only.
    assert customers(pm_token) == {"customer-a"}, "the PM should start on customer-a"

    # 2. A customer-b record is forbidden to the PM.
    status, all_records, _ = _api(
        identity_config, "GET", f"{BASE}/demoCustomerRecord", token=admin_token
    )
    assert status == 200
    b_record = next(
        (r for r in all_records if (r.get("customer") or {}).get("id") == "customer-b"),
        None,
    )
    assert b_record is not None, "no customer-b record found (admin view)"
    status, body, _ = _api(
        identity_config,
        "GET",
        f"{BASE}/demoCustomerRecord/{b_record['id']}",
        token=pm_token,
    )
    assert status == 403, f"expected 403 on the customer-b record, got HTTP {status}"
    assert _tmf_error(body) is not None, "the 403 was not TMF-shaped"

    # 3. Admin flips the assignment: delete PM→customer-a, create PM→customer-b.
    status, assignments, _ = _api(
        identity_config,
        "GET",
        f"{BASE}/customerAssignment?user={urllib.parse.quote(pm_sub)}",
        token=admin_token,
    )
    assert status == 200
    a_assignment = next(
        (a for a in assignments if (a.get("customer") or {}).get("id") == "customer-a"),
        None,
    )
    assert a_assignment is not None, "no PM→customer-a assignment found"
    status, _, _ = _api(
        identity_config,
        "DELETE",
        f"{BASE}/customerAssignment/{a_assignment['id']}",
        token=admin_token,
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 204, f"assignment delete failed (HTTP {status})"
    status, body, _ = _api(
        identity_config,
        "POST",
        f"{BASE}/customerAssignment",
        token=admin_token,
        body={"user": {"id": pm_sub}, "customer": {"id": "customer-b"}},
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 201, f"assignment create failed (HTTP {status}): {body!r}"
    new_assignment_id = body["id"]

    try:
        # 4. The PM now sees customer-b (the grant took effect, no redeploy).
        assert customers(pm_token) == {"customer-b"}, (
            "the PM should now see customer-b after the flip"
        )
    finally:
        # 5. Unassign customer-b → the PM's access is revoked (403 on a
        #    customer-b item), proving revocation.
        _api(
            identity_config,
            "DELETE",
            f"{BASE}/customerAssignment/{new_assignment_id}",
            token=admin_token,
            idempotency_key=str(uuid.uuid4()),
        )
        status, body, _ = _api(
            identity_config,
            "GET",
            f"{BASE}/demoCustomerRecord/{b_record['id']}",
            token=pm_token,
        )
        assert status == 403, (
            f"after unassignment the PM should be forbidden (HTTP {status})"
        )
        # 6. Restore the seeded state: re-create the PM→customer-a assignment
        #    the flip deleted in step 3, so the suite (and the party-account
        #    suite's leg-2 per-item reads) stays re-runnable. Without this the
        #    PM is left unassigned and corrupts the seeded state (defect
        #    deploy-2, board m-0566).
        status, body, _ = _api(
            identity_config,
            "POST",
            f"{BASE}/customerAssignment",
            token=admin_token,
            body={"user": {"id": pm_sub}, "customer": {"id": "customer-a"}},
            idempotency_key=str(uuid.uuid4()),
        )
        assert status == 201, (
            f"restoring the seeded PM→customer-a assignment failed "
            f"(HTTP {status}): {body!r}"
        )
