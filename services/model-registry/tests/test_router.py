"""Unit tests for the router dispatch + the auth/error posture (task 4.1).

Covers the dispatch of all 16 operations, the 401 TMF shape with no data
returned, and each error-mapping row (design §12; T-7/T-11).
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from conftest import ADMIN
from galaxy_common.testing import make_api_event

from model_registry import audit, bindings, profiles, resolution, router

BASE = "/tmf-api/modelRegistryManagement/v1"

VALID_ARN = (
    "arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-openai-a1b2c3"
)

PROFILE_ID = "9c1f4a2e-0000-4000-8000-000000000001"

CREATE_BODY = {
    "name": "reasoning",
    "provider": "openai",
    "baseUrl": "https://api.openai.com/v1",
    "modelId": "gpt-4o",
    "authType": "apiKey",
    "secretReference": VALID_ARN,
    "timeoutSeconds": 60,
    "maxTokens": 4096,
}


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


# --------------------------------------------------------------------------
# Dispatch of all 16 operations (identity comparison against the wired
# tmf_handler callables).
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("GET", f"{BASE}/modelProfile", profiles.list_model_profile_handler),
        ("POST", f"{BASE}/modelProfile", profiles.create_model_profile_handler),
        (
            "GET",
            f"{BASE}/modelProfile/{PROFILE_ID}",
            profiles.get_model_profile_handler,
        ),
        (
            "PATCH",
            f"{BASE}/modelProfile/{PROFILE_ID}",
            profiles.patch_model_profile_handler,
        ),
        (
            "DELETE",
            f"{BASE}/modelProfile/{PROFILE_ID}",
            profiles.delete_model_profile_handler,
        ),
        (
            "POST",
            f"{BASE}/modelProfile/{PROFILE_ID}/activate",
            profiles.activate_model_profile_handler,
        ),
        (
            "POST",
            f"{BASE}/modelProfile/{PROFILE_ID}/deactivate",
            profiles.deactivate_model_profile_handler,
        ),
        (
            "POST",
            f"{BASE}/modelProfile/{PROFILE_ID}/test",
            profiles.test_model_profile_handler,
        ),
        (
            "GET",
            f"{BASE}/modelProfileResolution/reasoning",
            resolution.resolve_model_profile_handler,
        ),
        ("GET", f"{BASE}/agentModelBinding", bindings.list_agent_model_binding_handler),
        (
            "POST",
            f"{BASE}/agentModelBinding",
            bindings.create_agent_model_binding_handler,
        ),
        (
            "GET",
            f"{BASE}/agentModelBinding/4d8e2b1a-0000-4000-8000-000000000001",
            bindings.get_agent_model_binding_handler,
        ),
        (
            "PATCH",
            f"{BASE}/agentModelBinding/4d8e2b1a-0000-4000-8000-000000000001",
            bindings.patch_agent_model_binding_handler,
        ),
        (
            "DELETE",
            f"{BASE}/agentModelBinding/4d8e2b1a-0000-4000-8000-000000000001",
            bindings.delete_agent_model_binding_handler,
        ),
        ("GET", f"{BASE}/registryAuditEntry", audit.list_registry_audit_entry_handler),
        (
            "GET",
            f"{BASE}/registryAuditEntry/7a6b5c4d-0000-4000-8000-000000000001",
            audit.get_registry_audit_entry_handler,
        ),
    ],
)
def test_all_sixteen_operations_dispatch(method: str, path: str, expected: Any) -> None:
    assert router._match_handler(path, method) is expected


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("PUT", f"{BASE}/modelProfile"),  # wrong method
        ("GET", f"{BASE}/modelProfile/{PROFILE_ID}/test"),  # test is POST-only
        (
            "DELETE",
            f"{BASE}/modelProfileResolution/reasoning",
        ),  # resolution is GET-only
        ("POST", f"{BASE}/registryAuditEntry"),  # audit is read-only
        ("GET", f"{BASE}/unknownResource"),  # unknown resource
        ("GET", f"{BASE}"),  # no resource
        ("GET", "/tmf-api/otherManagement/v1/modelProfile"),  # other base path
        ("GET", "/galaxy/model-registry/v1/modelProfile"),  # wrong base
    ],
)
def test_unmatched_routes_are_404(method: str, path: str) -> None:
    assert router._match_handler(path, method) is None
    result = router.handler(make_api_event(method=method, path=path), None)
    assert result["statusCode"] == 404
    body = _body(result)
    assert body["code"] and body["reason"]  # TMF Error shape
    # The 404 still carries the correlation header (T-11).
    assert result["headers"]["x-correlation-id"]


# --------------------------------------------------------------------------
# 401 — the TMF shape with no data returned (T-7)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", f"{BASE}/modelProfile"),
        ("POST", f"{BASE}/modelProfile"),
        ("GET", f"{BASE}/modelProfileResolution/reasoning"),
    ],
)
def test_unauthenticated_access_is_401_tmf_shape(method: str, path: str) -> None:
    """The spec scenario: a client without an access token gets a TMF-shaped
    401 and no profile data is returned. No caller is injected — the real
    ``authenticate`` runs and rejects the missing token (no network: the
    missing-token check precedes any JWKS fetch)."""
    result = router.handler(make_api_event(method=method, path=path), None)
    assert result["statusCode"] == 401
    body = _body(result)
    assert body["code"] == "401"
    assert body["reason"]  # non-empty reason
    assert result["headers"]["x-correlation-id"]
    # No protected data is returned.
    assert "name" not in (body or {})


# --------------------------------------------------------------------------
# Error-mapping rows (design §12)
# --------------------------------------------------------------------------


def test_400_invalid_input(as_caller, vp, dsql) -> None:
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/modelProfile",
            headers={"Idempotency-Key": "key-v"},
            body={**CREATE_BODY, "authType": "magic"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "InvalidInput"


def test_400_missing_idempotency_key(as_caller, vp, dsql) -> None:
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(method="POST", path=f"{BASE}/modelProfile", body=CREATE_BODY),
        None,
    )
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "MissingIdempotencyKey"


def test_403_forbidden(as_caller, vp, dsql) -> None:
    from conftest import NONADMIN

    as_caller(NONADMIN)
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/modelProfile",
            headers={"Idempotency-Key": "key-f"},
            body=CREATE_BODY,
        ),
        None,
    )
    assert result["statusCode"] == 403
    assert _body(result)["reason"] == "Forbidden"


def test_404_not_found(as_caller, vp, dsql) -> None:
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/modelProfile/11111111-1111-1111-1111-111111111111",
        ),
        None,
    )
    assert result["statusCode"] == 404
    assert _body(result)["reason"] == "NotFound"


def test_409_conflict(as_caller, vp, dsql) -> None:
    as_caller(ADMIN)
    for _ in range(2):
        router.handler(
            make_api_event(
                method="POST",
                path=f"{BASE}/modelProfile",
                headers={"Idempotency-Key": "key-dup-router"},
                body=CREATE_BODY,
            ),
            None,
        )
    # (the second create hits the unique constraint)
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/modelProfile",
            headers={"Idempotency-Key": "key-dup-router-2"},
            body=CREATE_BODY,
        ),
        None,
    )
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "Conflict"


def test_503_policy_service_unavailable_fail_closed(as_caller, vp, dsql) -> None:
    """T-7: a policy outage is a TMF-shaped 503 — **never allow**."""
    from conftest import FakePolicyClient

    as_caller(ADMIN)
    vp_client = FakePolicyClient(raises=TimeoutError("policy service down"))
    from model_registry import deps

    deps.set_vp_client(vp_client)
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/modelProfile",
            headers={"Idempotency-Key": "key-503"},
            body=CREATE_BODY,
        ),
        None,
    )
    assert result["statusCode"] == 503
    assert _body(result)["reason"] == "PolicyServiceUnavailable"
    # Fail closed: nothing was stored.
    assert not dsql.tables.get("model_registry_profile")


def test_500_contained(as_caller, vp, dsql) -> None:
    """An unexpected failure is contained as a TMF-shaped 500 with no
    internal detail."""
    as_caller(ADMIN)
    dsql._fail_on = "INSERT INTO model_registry_profile"
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/modelProfile",
            headers={"Idempotency-Key": "key-500"},
            body=CREATE_BODY,
        ),
        None,
    )
    assert result["statusCode"] == 500
    body = _body(result)
    assert body["reason"] == "InternalServerError"
    assert body["message"] == "Internal service error"
    # No internal detail is exposed.
    assert "DSQL unavailable" not in json.dumps(body)


# --------------------------------------------------------------------------
# Correlation (T-11)
# --------------------------------------------------------------------------


def test_correlation_id_echoed_on_every_response(as_caller, vp, dsql) -> None:
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/modelProfile",
            headers={"X-Correlation-Id": "corr-test-123"},
        ),
        None,
    )
    assert result["headers"]["x-correlation-id"] == "corr-test-123"


def test_correlation_id_carried_into_audit_and_events(
    as_caller, vp, dsql, publisher
) -> None:
    """T-11: the correlation id propagates through HTTP, the audit rows and
    the published events."""
    as_caller(ADMIN)
    router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/modelProfile",
            headers={"Idempotency-Key": "key-corr", "X-Correlation-Id": "corr-audit-1"},
            body=CREATE_BODY,
        ),
        None,
    )
    assert dsql.tables["model_registry_audit"][0]["correlation_id"] == "corr-audit-1"
    envelope = publisher.published[0]
    assert envelope["correlationid"] == "corr-audit-1"
    assert envelope["data"]["correlationId"] == "corr-audit-1"
