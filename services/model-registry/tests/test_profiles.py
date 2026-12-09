"""Unit tests for the eight model-profile handlers (task 4.2).

Covers each handler's happy path, the duplicate-name 409, the delete-
protection 409 naming the referencing records, the PATCH immutability, the
non-admin 403-no-side-effect and the activate/deactivate same-state 409
(spec scenarios: Model profiles are managed as named records — all 5;
Profiles can be disabled without deletion — both; Profile connectivity is
testable before use — test operation is admin-only).
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from conftest import ADMIN, CLIENT, NONADMIN
from galaxy_common.testing import make_api_event

from model_registry import repository, router

BASE = "/tmf-api/modelRegistryManagement/v1"

VALID_ARN = (
    "arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-openai-a1b2c3"
)

CREATE_BODY = {
    "name": "reasoning",
    "provider": "openai",
    "baseUrl": "https://api.openai.com/v1",
    "modelId": "gpt-4o",
    "authType": "apiKey",
    "secretReference": VALID_ARN,
    "timeoutSeconds": 60,
    "maxTokens": 4096,
    "fallbackProfileName": None,
}


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _create(conn: Any, name: str = "reasoning", **overrides: Any) -> dict[str, Any]:
    """Create a profile through the handler; return the created resource."""
    body = {**CREATE_BODY, "name": name, **overrides}
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/modelProfile",
            headers={"Idempotency-Key": f"key-{name}"},
            body=body,
        ),
        None,
    )
    assert result["statusCode"] == 201, _body(result)
    return _body(result)


# --------------------------------------------------------------------------
# createModelProfile
# --------------------------------------------------------------------------


def test_create_profile_happy_path(as_caller, vp, dsql, publisher) -> None:
    as_caller(ADMIN)
    resource = _create(dsql, "reasoning")
    assert resource["name"] == "reasoning"
    assert resource["state"] == "active"
    assert resource["@type"] == "ModelProfile"
    assert resource["href"].endswith(f"/modelProfile/{resource['id']}")
    # One transaction: profile + audit + outbox; published after commit.
    assert len(dsql.tables["model_registry_audit"]) == 1
    audit_row = dsql.tables["model_registry_audit"][0]
    assert audit_row["action"] == "profile.create"
    assert audit_row["actor"] == "user-admin"
    assert audit_row["actor_kind"] == "user"
    assert len(dsql.tables["model_registry_outbox"]) == 1
    assert len(publisher.published) == 1
    envelope = publisher.published[0]
    assert envelope["source"] == "urn:galaxy:model-registry"
    assert envelope["type"] == "galaxy.model-registry.ModelProfileStateChangeEvent"
    assert envelope["subject"] == resource["id"]
    assert "orderid" not in envelope  # non-order event
    assert envelope["data"]["event"]["modelProfile"]["changeType"] == "created"
    # The outbox row is marked published (conditional mark).
    assert dsql.tables["model_registry_outbox"][0]["published_at"] is not None


def test_create_profile_requires_idempotency_key(as_caller, vp, dsql) -> None:
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(method="POST", path=f"{BASE}/modelProfile", body=CREATE_BODY),
        None,
    )
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "MissingIdempotencyKey"
    assert not dsql.tables.get("model_registry_profile")


def test_duplicate_profile_name_is_409_naming_the_existing(as_caller, vp, dsql) -> None:
    as_caller(ADMIN)
    _create(dsql, "reasoning")
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/modelProfile",
            headers={"Idempotency-Key": "key-2"},
            body={**CREATE_BODY, "provider": "anthropic"},
        ),
        None,
    )
    assert result["statusCode"] == 409
    body = _body(result)
    assert body["reason"] == "Conflict"
    assert "reasoning" in body["message"]
    # No second record is stored; the aborted transaction published nothing.
    assert len(dsql.tables["model_registry_profile"]) == 1
    assert len(dsql.tables["model_registry_audit"]) == 1
    assert len(dsql.tables["model_registry_outbox"]) == 1


def test_invalid_profile_is_400_naming_the_field(as_caller, vp, dsql) -> None:
    as_caller(ADMIN)
    for body, field in (
        ({**CREATE_BODY, "baseUrl": ""}, "baseUrl"),
        ({**CREATE_BODY, "authType": "magic"}, "authType"),
        ({**CREATE_BODY, "timeoutSeconds": -5}, "timeoutSeconds"),
        ({**CREATE_BODY, "maxTokens": 0}, "maxTokens"),
        ({**CREATE_BODY, "secretReference": "sk-proj-rawvalue"}, "secretReference"),
    ):
        result = router.handler(
            make_api_event(
                method="POST",
                path=f"{BASE}/modelProfile",
                headers={"Idempotency-Key": "key-x"},
                body=body,
            ),
            None,
        )
        assert result["statusCode"] == 400, (field, _body(result))
        assert field in (_body(result)["message"] or "")
    assert not dsql.tables.get("model_registry_profile")


def test_secret_prefix_env_scopes_secret_reference_validation(
    as_caller, vp, dsql, monkeypatch: pytest.MonkeyPatch
) -> None:
    """review-code-2/SEC-02: ``GALAXY_MODEL_SECRET_PREFIX`` (set by the stack)
    scopes the secret-reference validation — the env var is now read, not
    dead config. A reference under the configured prefix passes; one under
    only the default prefix is refused while the custom prefix is active."""
    as_caller(ADMIN)
    custom_arn = (
        "arn:aws:secretsmanager:us-east-2:111122223333:secret:custom-model-x1y2z3"
    )
    monkeypatch.setenv(
        "GALAXY_MODEL_SECRET_PREFIX",
        "arn:aws:secretsmanager:us-east-2:111122223333:secret:custom-model-",
    )
    # The default-prefix reference is refused while the custom prefix is set.
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/modelProfile",
            headers={"Idempotency-Key": "key-prefix-1"},
            body={**CREATE_BODY, "name": "default-prefixed"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert "secretReference" in (_body(result)["message"] or "")
    # The custom-prefix reference passes.
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/modelProfile",
            headers={"Idempotency-Key": "key-prefix-2"},
            body={
                **CREATE_BODY,
                "name": "custom-prefixed",
                "secretReference": custom_arn,
            },
        ),
        None,
    )
    assert result["statusCode"] == 201, _body(result)


def test_nonexistent_fallback_is_400_naming_it(as_caller, vp, dsql) -> None:
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/modelProfile",
            headers={"Idempotency-Key": "key-fb"},
            body={**CREATE_BODY, "fallbackProfileName": "turbo"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert "turbo" in (_body(result)["message"] or "")


def test_non_admin_create_is_403_with_no_side_effect(as_caller, vp, dsql) -> None:
    as_caller(NONADMIN)
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/modelProfile",
            headers={"Idempotency-Key": "key-n"},
            body=CREATE_BODY,
        ),
        None,
    )
    assert result["statusCode"] == 403
    assert _body(result)["reason"] == "Forbidden"
    # T-7: no side effect — nothing stored, nothing published.
    assert not dsql.tables.get("model_registry_profile")
    assert not dsql.tables.get("model_registry_audit")
    assert not dsql.tables.get("model_registry_outbox")


def test_client_create_is_403(as_caller, vp, dsql) -> None:
    as_caller(CLIENT)
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/modelProfile",
            headers={"Idempotency-Key": "key-c"},
            body=CREATE_BODY,
        ),
        None,
    )
    assert result["statusCode"] == 403


# --------------------------------------------------------------------------
# list / get
# --------------------------------------------------------------------------


def test_list_profiles_paging_headers_and_filters(as_caller, vp, dsql) -> None:
    as_caller(ADMIN)
    _create(dsql, "reasoning")
    _create(dsql, "fast", provider="anthropic", baseUrl="https://api.anthropic.com")
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/modelProfile"), None
    )
    assert result["statusCode"] == 200
    assert result["headers"]["x-total-count"] == "2"
    assert result["headers"]["x-result-count"] == "2"
    result = router.handler(
        make_api_event(
            method="GET", path=f"{BASE}/modelProfile", query_string="provider=anthropic"
        ),
        None,
    )
    assert _body(result)[0]["name"] == "fast"
    result = router.handler(
        make_api_event(
            method="GET", path=f"{BASE}/modelProfile", query_string="state=bogus"
        ),
        None,
    )
    assert result["statusCode"] == 400
    # fields= allow-list.
    result = router.handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/modelProfile",
            query_string="fields=name,provider",
        ),
        None,
    )
    item = _body(result)[0]
    assert set(item) == {"id", "href", "@type", "name", "provider"}
    result = router.handler(
        make_api_event(
            method="GET", path=f"{BASE}/modelProfile", query_string="fields=nope"
        ),
        None,
    )
    assert result["statusCode"] == 400


def test_get_profile_404(as_caller, vp, dsql) -> None:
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


def test_any_authenticated_caller_may_read(as_caller, vp, dsql) -> None:
    """Reads are available to any authenticated caller (D11/R3) — a non-admin
    user and a Client both read."""
    as_caller(ADMIN)
    resource = _create(dsql)
    for caller in (NONADMIN, CLIENT):
        as_caller(caller)
        result = router.handler(
            make_api_event(method="GET", path=f"{BASE}/modelProfile/{resource['id']}"),
            None,
        )
        assert result["statusCode"] == 200
        # The response carries the secret reference identifier, never a value.
        assert _body(result)["secretReference"] == VALID_ARN


# --------------------------------------------------------------------------
# patchModelProfile
# --------------------------------------------------------------------------


def test_patch_changes_only_addressed_fields(as_caller, vp, dsql) -> None:
    as_caller(ADMIN)
    resource = _create(dsql)
    result = router.handler(
        make_api_event(
            method="PATCH",
            path=f"{BASE}/modelProfile/{resource['id']}",
            headers={"Idempotency-Key": "key-patch"},
            body={"modelId": "gpt-4.1"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    updated = _body(result)
    assert updated["modelId"] == "gpt-4.1"
    assert updated["name"] == "reasoning"
    assert updated["provider"] == "openai"
    assert updated["timeoutSeconds"] == 60
    # The audit records the changed field (old/new).
    audit_row = dsql.tables["model_registry_audit"][-1]
    assert audit_row["action"] == "profile.update"
    assert {"field": "modelId", "oldValue": "gpt-4o", "newValue": "gpt-4.1"} in (
        audit_row["changed_fields"]
    )


def test_patch_secret_reference_rotation_records_identifiers_only(
    as_caller, vp, dsql
) -> None:
    """T-6: the audit records the old/new reference identifiers, never a
    value."""
    as_caller(ADMIN)
    resource = _create(dsql)
    new_ref = "arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-openai-z9y8x7"
    result = router.handler(
        make_api_event(
            method="PATCH",
            path=f"{BASE}/modelProfile/{resource['id']}",
            headers={"Idempotency-Key": "key-rotate"},
            body={"secretReference": new_ref},
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert _body(result)["secretReference"] == new_ref
    audit_row = dsql.tables["model_registry_audit"][-1]
    change = next(
        c for c in audit_row["changed_fields"] if c["field"] == "secretReference"
    )
    assert change["oldValue"] == VALID_ARN
    assert change["newValue"] == new_ref


@pytest.mark.parametrize("field", ["name", "state"])
def test_patch_cannot_set_immutable_fields(as_caller, vp, dsql, field: str) -> None:
    """T-5: ``name``/``state`` are immutable through PATCH."""
    as_caller(ADMIN)
    resource = _create(dsql)
    result = router.handler(
        make_api_event(
            method="PATCH",
            path=f"{BASE}/modelProfile/{resource['id']}",
            headers={"Idempotency-Key": "key-imm"},
            body={field: "whatever"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert field in (_body(result)["message"] or "")


def test_patch_unknown_field_is_400(as_caller, vp, dsql) -> None:
    as_caller(ADMIN)
    resource = _create(dsql)
    result = router.handler(
        make_api_event(
            method="PATCH",
            path=f"{BASE}/modelProfile/{resource['id']}",
            headers={"Idempotency-Key": "key-unknown"},
            body={"apiKey": "sk-..."},
        ),
        None,
    )
    assert result["statusCode"] == 400


def test_patch_cycle_is_400_reporting_the_cycle(as_caller, vp, dsql) -> None:
    """The spec scenario: reasoning declares fallback fast; updating fast to
    declare fallback reasoning is rejected reporting the cycle."""
    as_caller(ADMIN)
    fast = _create(dsql, "fast")
    _create(dsql, "reasoning", fallbackProfileName="fast")
    result = router.handler(
        make_api_event(
            method="PATCH",
            path=f"{BASE}/modelProfile/{fast['id']}",
            headers={"Idempotency-Key": "key-cycle"},
            body={"fallbackProfileName": "reasoning"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert "fast → reasoning → fast" in (_body(result)["message"] or "")
    # Profile fast is unchanged.
    assert dsql.tables["model_registry_profile"][0]["fallback_profile_name"] is None


# --------------------------------------------------------------------------
# deleteModelProfile
# --------------------------------------------------------------------------


def test_delete_unreferenced_profile(as_caller, vp, dsql, publisher) -> None:
    as_caller(ADMIN)
    resource = _create(dsql)
    result = router.handler(
        make_api_event(
            method="DELETE",
            path=f"{BASE}/modelProfile/{resource['id']}",
            headers={"Idempotency-Key": "key-del"},
        ),
        None,
    )
    assert result["statusCode"] == 204
    assert not dsql.tables["model_registry_profile"]
    assert dsql.tables["model_registry_audit"][-1]["action"] == "profile.delete"
    assert len(publisher.published) == 2  # create + delete
    assert (
        publisher.published[-1]["data"]["event"]["modelProfile"]["changeType"]
        == "deleted"
    )


def test_delete_referenced_profile_is_409_naming_the_binding(
    as_caller, vp, dsql
) -> None:
    """The spec scenario: deleting a profile a binding references is refused
    naming the referencing binding; the profile still exists."""
    as_caller(ADMIN)
    resource = _create(dsql)
    # A binding referencing the profile (seeded directly — the binding
    # handlers are exercised in test_resolution_bindings.py).
    dsql.seed(
        "model_registry_binding",
        [
            {
                "id": "4d8e2b1a-0000-4000-8000-000000000001",
                "agent": "order-intake",
                "profile_name": "reasoning",
                "created_at": "2026-12-08T10:02:00+00:00",
                "updated_at": "2026-12-08T10:02:00+00:00",
            }
        ],
    )
    result = router.handler(
        make_api_event(
            method="DELETE",
            path=f"{BASE}/modelProfile/{resource['id']}",
            headers={"Idempotency-Key": "key-del-ref"},
        ),
        None,
    )
    assert result["statusCode"] == 409
    message = _body(result)["message"] or ""
    assert "order-intake" in message
    assert "reasoning" in message
    # The profile still exists.
    assert len(dsql.tables["model_registry_profile"]) == 1


def test_delete_referenced_by_fallback_is_409(as_caller, vp, dsql) -> None:
    as_caller(ADMIN)
    fast = _create(dsql, "fast")
    _create(dsql, "reasoning", fallbackProfileName="fast")
    result = router.handler(
        make_api_event(
            method="DELETE",
            path=f"{BASE}/modelProfile/{fast['id']}",
            headers={"Idempotency-Key": "key-del-fb"},
        ),
        None,
    )
    assert result["statusCode"] == 409
    assert "reasoning" in (_body(result)["message"] or "")


# --------------------------------------------------------------------------
# activate / deactivate
# --------------------------------------------------------------------------


def test_deactivate_then_activate(as_caller, vp, dsql, publisher) -> None:
    as_caller(ADMIN)
    resource = _create(dsql)
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/modelProfile/{resource['id']}/deactivate",
            headers={"Idempotency-Key": "key-off"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "inactive"
    assert dsql.tables["model_registry_audit"][-1]["action"] == "profile.deactivate"
    assert (
        publisher.published[-1]["data"]["event"]["modelProfile"]["changeType"]
        == "deactivated"
    )
    assert (
        publisher.published[-1]["data"]["event"]["modelProfile"]["state"] == "inactive"
    )

    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/modelProfile/{resource['id']}/activate",
            headers={"Idempotency-Key": "key-on"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert _body(result)["state"] == "active"
    assert dsql.tables["model_registry_audit"][-1]["action"] == "profile.activate"


def test_activate_already_active_is_409(as_caller, vp, dsql) -> None:
    as_caller(ADMIN)
    resource = _create(dsql)
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/modelProfile/{resource['id']}/activate",
            headers={"Idempotency-Key": "key-on2"},
        ),
        None,
    )
    assert result["statusCode"] == 409
    assert "already active" in (_body(result)["message"] or "")


def test_deactivate_already_inactive_is_409(as_caller, vp, dsql) -> None:
    as_caller(ADMIN)
    resource = _create(dsql)
    for _ in range(1):
        router.handler(
            make_api_event(
                method="POST",
                path=f"{BASE}/modelProfile/{resource['id']}/deactivate",
                headers={"Idempotency-Key": "key-off2"},
            ),
            None,
        )
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/modelProfile/{resource['id']}/deactivate",
            headers={"Idempotency-Key": "key-off3"},
        ),
        None,
    )
    assert result["statusCode"] == 409


def test_concurrent_deactivate_lost_race_is_409_with_single_transition(
    as_caller, vp, dsql, publisher, monkeypatch: pytest.MonkeyPatch
) -> None:
    """review-code-4: two concurrent deactivates — the loser read the state
    BEFORE the winner committed (a stale read), so its **guarded** transition
    matches zero rows; the loser reports the accurate 409 and writes NO second
    audit row and NO second event (one transition per logical change)."""
    as_caller(ADMIN)
    resource = _create(dsql)
    # The winner commits first: the profile is now inactive.
    win = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/modelProfile/{resource['id']}/deactivate",
            headers={"Idempotency-Key": "key-off-race"},
        ),
        None,
    )
    assert win["statusCode"] == 200
    audit_count = len(dsql.tables["model_registry_audit"])
    published_count = len(publisher.published)

    # The loser's tx1 read saw state=active (stale — before the winner
    # committed); every later read (the guarded re-check) sees the real row.
    real_get = repository.get_profile_by_id
    stale_row = {**dsql.tables["model_registry_profile"][0], "state": "active"}
    calls = {"n": 0}

    def stale_then_real(conn: Any, profile_id: str) -> dict[str, Any] | None:
        calls["n"] += 1
        if calls["n"] == 1:
            return stale_row
        return real_get(conn, profile_id)

    monkeypatch.setattr(repository, "get_profile_by_id", stale_then_real)
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/modelProfile/{resource['id']}/deactivate",
            headers={"Idempotency-Key": "key-off-race-2"},
        ),
        None,
    )
    assert result["statusCode"] == 409
    assert "already inactive" in (_body(result)["message"] or "")
    # No second audit row, no second event — the guarded UPDATE matched zero
    # rows, so the loser wrote nothing.
    assert len(dsql.tables["model_registry_audit"]) == audit_count
    assert len(publisher.published) == published_count


def test_state_change_requires_idempotency_key(as_caller, vp, dsql) -> None:
    as_caller(ADMIN)
    resource = _create(dsql)
    result = router.handler(
        make_api_event(
            method="POST", path=f"{BASE}/modelProfile/{resource['id']}/deactivate"
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "MissingIdempotencyKey"


# --------------------------------------------------------------------------
# testModelProfile (admin-only probe)
# --------------------------------------------------------------------------


def test_test_profile_healthy(
    as_caller, vp, dsql, secrets_client, probe_transport, public_resolver
) -> None:
    as_caller(ADMIN)
    secrets_client.secrets[VALID_ARN] = "sk-test-value"
    resource = _create(dsql)
    result = router.handler(
        make_api_event(
            method="POST", path=f"{BASE}/modelProfile/{resource['id']}/test"
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["status"] == "healthy"
    assert body.get("reason") is None
    assert body["profile"]["id"] == resource["id"]
    # One bounded provider call was made.
    assert len(probe_transport.calls) == 1
    # The profile record is unchanged.
    assert dsql.tables["model_registry_profile"][0]["state"] == "active"


def test_test_profile_non_admin_is_403_with_no_provider_call(
    as_caller, vp, dsql, secrets_client, probe_transport, public_resolver
) -> None:
    """The spec scenario: a non-admin gets a TMF-shaped 403 and **no provider
    call is made** (T-7)."""
    as_caller(ADMIN)
    secrets_client.secrets[VALID_ARN] = "sk-test-value"
    resource = _create(dsql)
    as_caller(NONADMIN)
    result = router.handler(
        make_api_event(
            method="POST", path=f"{BASE}/modelProfile/{resource['id']}/test"
        ),
        None,
    )
    assert result["statusCode"] == 403
    assert _body(result)["reason"] == "Forbidden"
    # No provider call, no secret fetch (the Cedar gate runs before the probe).
    assert len(probe_transport.calls) == 0
    assert secrets_client.value_calls == []


def test_test_profile_needs_no_idempotency_key(
    as_caller, vp, dsql, secrets_client, probe_transport, public_resolver
) -> None:
    """The probe is side-effect-free: no ``Idempotency-Key`` required."""
    as_caller(ADMIN)
    secrets_client.secrets[VALID_ARN] = "sk-test-value"
    resource = _create(dsql)
    result = router.handler(
        make_api_event(
            method="POST", path=f"{BASE}/modelProfile/{resource['id']}/test"
        ),
        None,
    )
    assert result["statusCode"] == 200  # not 400 MissingIdempotencyKey
