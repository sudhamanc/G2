"""Unit tests for the two audit handlers (task 4.4).

Covers the admin-only 403-no-records, the filters, the changed-fields shape
and the reference-identifier-only rule (spec: Profile changes are audited —
audit trail is admin-only; T-6/T-7).
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from conftest import ADMIN, CLIENT, NONADMIN
from galaxy_common.testing import make_api_event

from model_registry import router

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
}


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _create_profile(
    dsql: Any, name: str = "reasoning", **overrides: Any
) -> dict[str, Any]:
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/modelProfile",
            headers={"Idempotency-Key": f"key-{name}"},
            body={**CREATE_BODY, "name": name, **overrides},
        ),
        None,
    )
    assert result["statusCode"] == 201, _body(result)
    return _body(result)


def _create_binding(dsql: Any, agent: str, profile: str) -> dict[str, Any]:
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/agentModelBinding",
            headers={"Idempotency-Key": f"key-{agent}"},
            body={"agent": agent, "profileName": profile},
        ),
        None,
    )
    assert result["statusCode"] == 201, _body(result)
    return _body(result)


# --------------------------------------------------------------------------
# Admin-only (T-7)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("caller", [NONADMIN, CLIENT])
def test_audit_is_admin_only_403_no_records(as_caller, vp, dsql, caller: Any) -> None:
    """The spec scenario: a non-admin gets a TMF-shaped 403 and **no audit
    records are returned**."""
    as_caller(ADMIN)
    _create_profile(dsql)  # an audit entry exists
    as_caller(caller)
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/registryAuditEntry"), None
    )
    assert result["statusCode"] == 403
    assert _body(result)["reason"] == "Forbidden"
    assert result["body"] == "" or "changedFields" not in result["body"]
    # The single-item read is gated too.
    result = router.handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/registryAuditEntry/11111111-1111-1111-1111-111111111111",
        ),
        None,
    )
    assert result["statusCode"] == 403


def test_admin_reads_the_trail(as_caller, vp, dsql) -> None:
    as_caller(ADMIN)
    resource = _create_profile(dsql)
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/registryAuditEntry"), None
    )
    assert result["statusCode"] == 200
    entries = _body(result)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["@type"] == "RegistryAuditEntry"
    assert entry["actor"] == "user-admin"
    assert entry["actorKind"] == "user"
    assert entry["action"] == "profile.create"
    assert entry["targetType"] == "modelProfile"
    assert entry["targetId"] == resource["id"]
    assert entry["targetName"] == "reasoning"
    assert entry["correlationId"]  # T-11: the correlation id is carried
    assert entry["createdAt"]
    # The changed-fields shape: [{field, oldValue, newValue}].
    fields = {c["field"]: c for c in entry["changedFields"]}
    assert fields["modelId"]["oldValue"] is None
    assert fields["modelId"]["newValue"] == "gpt-4o"
    # The secret reference is recorded as its identifier — never a value (T-6).
    assert fields["secretReference"]["newValue"] == VALID_ARN


def test_audit_entry_omits_changed_fields_when_null(as_caller, vp, dsql) -> None:
    """test-1/ST108: a NULL ``changed_fields`` (every **profile-delete** audit
    entry) must NOT emit ``"changedFields": null`` — the contract declares the
    property optional and ``type: array``, so it is **omitted** instead."""
    as_caller(ADMIN)
    resource = _create_profile(dsql)
    # Delete the profile — the delete audit entry records changed_fields=NULL.
    result = router.handler(
        make_api_event(
            method="DELETE",
            path=f"{BASE}/modelProfile/{resource['id']}",
            headers={"Idempotency-Key": "key-del"},
        ),
        None,
    )
    assert result["statusCode"] == 204
    entries = _body(
        router.handler(
            make_api_event(method="GET", path=f"{BASE}/registryAuditEntry"), None
        )
    )
    delete_entry = next(e for e in entries if e["action"] == "profile.delete")
    assert "changedFields" not in delete_entry
    # An entry WITH changes still carries the array.
    create_entry = next(e for e in entries if e["action"] == "profile.create")
    assert isinstance(create_entry["changedFields"], list)
    assert create_entry["changedFields"]


def test_audit_get_by_id(as_caller, vp, dsql) -> None:
    as_caller(ADMIN)
    _create_profile(dsql)
    listed = _body(
        router.handler(
            make_api_event(method="GET", path=f"{BASE}/registryAuditEntry"), None
        )
    )
    entry_id = listed[0]["id"]
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/registryAuditEntry/{entry_id}"), None
    )
    assert result["statusCode"] == 200
    assert _body(result)["id"] == entry_id
    result = router.handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/registryAuditEntry/11111111-1111-1111-1111-111111111111",
        ),
        None,
    )
    assert result["statusCode"] == 404


# --------------------------------------------------------------------------
# Filters + newest-first + changed-fields rules
# --------------------------------------------------------------------------


def test_audit_filters(as_caller, vp, dsql) -> None:
    as_caller(ADMIN)
    _create_profile(dsql)
    _create_profile(
        dsql, "fast", provider="anthropic", baseUrl="https://api.anthropic.com"
    )
    _create_binding(dsql, "order-intake", "reasoning")
    # targetType filter.
    result = router.handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/registryAuditEntry",
            query_string="targetType=agentModelBinding",
        ),
        None,
    )
    entries = _body(result)
    assert len(entries) == 1
    assert entries[0]["targetType"] == "agentModelBinding"
    assert entries[0]["action"] == "binding.create"
    # action filter.
    result = router.handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/registryAuditEntry",
            query_string="action=profile.create",
        ),
        None,
    )
    assert len(_body(result)) == 2
    # targetId filter.
    result = router.handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/registryAuditEntry",
            query_string=f"targetId={entries[0]['targetId']}",
        ),
        None,
    )
    assert len(_body(result)) == 1
    # Out-of-enum targetType is a 400.
    result = router.handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/registryAuditEntry",
            query_string="targetType=bogus",
        ),
        None,
    )
    assert result["statusCode"] == 400


def test_audit_newest_first(as_caller, vp, dsql) -> None:
    as_caller(ADMIN)
    _create_profile(dsql)
    _create_profile(
        dsql, "fast", provider="anthropic", baseUrl="https://api.anthropic.com"
    )
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/registryAuditEntry"), None
    )
    entries = _body(result)
    assert len(entries) == 2
    assert result["headers"]["x-total-count"] == "2"
    # The SQL orders newest first (created_at DESC, id DESC).
    selects = [
        sql for sql, _ in dsql.sql_for("FROM model_registry_audit") if "ORDER BY" in sql
    ]
    assert selects and "ORDER BY created_at DESC, id DESC" in selects[0]


def test_rebind_audit_records_old_and_new_profile_names(as_caller, vp, dsql) -> None:
    """The spec scenario: the rebind audit names the agent, the old profile
    name and the new profile name."""
    as_caller(ADMIN)
    _create_profile(dsql, "reasoning")
    _create_profile(
        dsql, "fast", provider="anthropic", baseUrl="https://api.anthropic.com"
    )
    binding = _create_binding(dsql, "order-intake", "reasoning")
    router.handler(
        make_api_event(
            method="PATCH",
            path=f"{BASE}/agentModelBinding/{binding['id']}",
            headers={"Idempotency-Key": "key-rebind-audit"},
            body={"profileName": "fast"},
        ),
        None,
    )
    result = router.handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/registryAuditEntry",
            query_string="action=binding.rebind",
        ),
        None,
    )
    entries = _body(result)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["actor"] == "user-admin"
    assert entry["targetName"] == "order-intake"
    change = next(c for c in entry["changedFields"] if c["field"] == "profileName")
    assert change["oldValue"] == "reasoning"
    assert change["newValue"] == "fast"


def test_secret_reference_rotation_audit_records_identifiers_only(
    as_caller, vp, dsql
) -> None:
    """T-6: the audit records the old/new reference identifiers, never a
    value."""
    as_caller(ADMIN)
    resource = _create_profile(dsql)
    new_ref = "arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-openai-z9y8x7"
    router.handler(
        make_api_event(
            method="PATCH",
            path=f"{BASE}/modelProfile/{resource['id']}",
            headers={"Idempotency-Key": "key-rotate-audit"},
            body={"secretReference": new_ref},
        ),
        None,
    )
    result = router.handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/registryAuditEntry",
            query_string="action=profile.update",
        ),
        None,
    )
    entry = _body(result)[0]
    change = next(c for c in entry["changedFields"] if c["field"] == "secretReference")
    assert change["oldValue"] == VALID_ARN
    assert change["newValue"] == new_ref
    # No credential value anywhere in the entry.
    rendered = json.dumps(entry)
    assert "sk-" not in rendered
