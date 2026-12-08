"""Unit tests for the resolution + binding handlers (task 4.3).

Covers the resolution pass-through, the binding-to-nonexistent-profile 400,
the duplicate-agent 409, the rebind audit + immediate re-resolution and the
agent immutability (spec: Agents bind to profiles by name only — all 4
scenarios; Profiles resolve to runtime model configuration).
"""

from __future__ import annotations

import json
from typing import Any

from botocore.exceptions import ClientError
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
# resolveModelProfile (the D3 sequence through the handler)
# --------------------------------------------------------------------------


def test_resolution_returns_full_config(as_caller, vp, dsql, secrets_client) -> None:
    as_caller(ADMIN)
    secrets_client.secrets[VALID_ARN] = "sk-test-value"
    _create_profile(dsql, "reasoning", fallbackProfileName=None)
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/modelProfileResolution/reasoning"),
        None,
    )
    assert result["statusCode"] == 200
    config = _body(result)
    assert config["profileName"] == "reasoning"
    assert config["provider"] == "openai"
    assert config["baseUrl"] == "https://api.openai.com/v1"
    assert config["modelId"] == "gpt-4o"
    assert config["authType"] == "apiKey"
    assert config["secretReference"] == VALID_ARN
    assert config["timeoutSeconds"] == 60
    assert config["maxTokens"] == 4096
    assert config["resolvedAt"]
    # R3: the reference identifier only — never a value. The registry never
    # fetched a value (no GetSecretValue at resolution).
    assert secrets_client.value_calls == []
    assert secrets_client.describe_calls == [VALID_ARN]


def test_resolution_repeatable_and_side_effect_free(
    as_caller, vp, dsql, secrets_client
) -> None:
    as_caller(ADMIN)
    secrets_client.secrets[VALID_ARN] = "sk-test-value"
    resource = _create_profile(dsql)
    first = router.handler(
        make_api_event(method="GET", path=f"{BASE}/modelProfileResolution/reasoning"),
        None,
    )
    second = router.handler(
        make_api_event(method="GET", path=f"{BASE}/modelProfileResolution/reasoning"),
        None,
    )
    assert first["statusCode"] == second["statusCode"] == 200
    a, b = _body(first), _body(second)
    assert {k: v for k, v in a.items() if k != "resolvedAt"} == {
        k: v for k, v in b.items() if k != "resolvedAt"
    }
    # The profile record is unchanged by resolution.
    row = dsql.tables["model_registry_profile"][0]
    assert row["state"] == "active"
    assert row["name"] == resource["name"]


def test_resolution_three_distinguishable_failures(
    as_caller, vp, dsql, secrets_client
) -> None:
    as_caller(ADMIN)
    # Seed the three failure profiles directly (the create path always
    # starts active; the dangling profile references a missing secret).
    dsql.seed(
        "model_registry_profile",
        [
            {
                "id": "22222222-2222-4222-8222-222222222222",
                "name": "off",
                "provider": "openai",
                "base_url": "https://api.openai.com/v1",
                "model_id": "gpt-4o",
                "auth_type": "apiKey",
                "secret_reference": VALID_ARN,
                "timeout_seconds": 60,
                "max_tokens": 4096,
                "fallback_profile_name": None,
                "state": "inactive",
                "created_at": "2026-12-08T10:00:00+00:00",
                "updated_at": "2026-12-08T10:00:00+00:00",
            },
            {
                "id": "33333333-3333-4333-8333-333333333333",
                "name": "dangling",
                "provider": "openai",
                "base_url": "https://api.openai.com/v1",
                "model_id": "gpt-4o",
                "auth_type": "apiKey",
                "secret_reference": (
                    "arn:aws:secretsmanager:us-east-2:111122223333:"
                    "secret:galaxy-model-gone"
                ),
                "timeout_seconds": 60,
                "max_tokens": 4096,
                "fallback_profile_name": None,
                "state": "active",
                "created_at": "2026-12-08T10:00:00+00:00",
                "updated_at": "2026-12-08T10:00:00+00:00",
            },
        ],
    )
    outcomes = []
    for name in ("turbo", "off", "dangling"):
        result = router.handler(
            make_api_event(method="GET", path=f"{BASE}/modelProfileResolution/{name}"),
            None,
        )
        outcomes.append((result["statusCode"], _body(result)["reason"]))
    assert outcomes == [
        (404, "ProfileNotFound"),
        (409, "ProfileDeactivated"),
        (409, "SecretReferenceMissing"),
    ]


def test_resolution_inaccessible_secret_is_503(
    as_caller, vp, dsql, secrets_client
) -> None:
    as_caller(ADMIN)
    _create_profile(dsql)

    def denied(*_args: Any, **_kwargs: Any) -> Any:
        raise ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": "no"}},
            "DescribeSecret",
        )

    secrets_client.describe_secret = denied  # type: ignore[method-assign]
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/modelProfileResolution/reasoning"),
        None,
    )
    assert result["statusCode"] == 503
    assert _body(result)["reason"] == "SecretStoreUnavailable"


def test_resolution_available_to_any_authenticated_caller(
    as_caller, vp, dsql, secrets_client
) -> None:
    """D11/R3: any authenticated User or Client resolves (the agents resolve
    through the runtime's service identity)."""
    as_caller(ADMIN)
    secrets_client.secrets[VALID_ARN] = "sk-test-value"
    _create_profile(dsql)
    for caller in (NONADMIN, CLIENT):
        as_caller(caller)
        result = router.handler(
            make_api_event(
                method="GET", path=f"{BASE}/modelProfileResolution/reasoning"
            ),
            None,
        )
        assert result["statusCode"] == 200


# --------------------------------------------------------------------------
# agentModelBinding handlers
# --------------------------------------------------------------------------


def test_create_binding_happy_path(as_caller, vp, dsql, publisher) -> None:
    as_caller(ADMIN)
    _create_profile(dsql)
    binding = _create_binding(dsql, "order-intake", "reasoning")
    assert binding["agent"] == "order-intake"
    assert binding["profileName"] == "reasoning"
    assert dsql.tables["model_registry_audit"][-1]["action"] == "binding.create"
    assert len(publisher.published) == 2  # profile create + binding create
    envelope = publisher.published[-1]
    assert envelope["type"] == "galaxy.model-registry.AgentModelBindingChangeEvent"
    assert envelope["subject"] == binding["id"]
    assert "orderid" not in envelope
    body = envelope["data"]["event"]["agentModelBinding"]
    assert body["changeType"] == "created"
    assert body["previousProfileName"] is None
    assert body["profileName"] == "reasoning"


def test_binding_to_nonexistent_profile_is_400_naming_it(as_caller, vp, dsql) -> None:
    """The spec scenario: binding to profile ``turbo`` (no such profile) fails
    naming it; no binding is stored."""
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/agentModelBinding",
            headers={"Idempotency-Key": "key-turbo"},
            body={"agent": "order-intake", "profileName": "turbo"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert "turbo" in (_body(result)["message"] or "")
    assert not dsql.tables.get("model_registry_binding")


def test_duplicate_agent_is_409(as_caller, vp, dsql) -> None:
    as_caller(ADMIN)
    _create_profile(dsql)
    _create_binding(dsql, "order-intake", "reasoning")
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/agentModelBinding",
            headers={"Idempotency-Key": "key-dup"},
            body={"agent": "order-intake", "profileName": "reasoning"},
        ),
        None,
    )
    assert result["statusCode"] == 409
    assert "order-intake" in (_body(result)["message"] or "")
    assert len(dsql.tables["model_registry_binding"]) == 1


def test_binding_requires_idempotency_key(as_caller, vp, dsql) -> None:
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/agentModelBinding",
            body={"agent": "order-intake", "profileName": "reasoning"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "MissingIdempotencyKey"


def test_non_admin_binding_mutation_is_403(as_caller, vp, dsql) -> None:
    as_caller(ADMIN)
    _create_profile(dsql)
    as_caller(NONADMIN)
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/agentModelBinding",
            headers={"Idempotency-Key": "key-na"},
            body={"agent": "order-intake", "profileName": "reasoning"},
        ),
        None,
    )
    assert result["statusCode"] == 403
    assert not dsql.tables.get("model_registry_binding")


def test_list_bindings_agent_filter(as_caller, vp, dsql) -> None:
    as_caller(ADMIN)
    _create_profile(dsql)
    _create_binding(dsql, "order-intake", "reasoning")
    result = router.handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/agentModelBinding",
            query_string="agent=order-intake",
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert _body(result)[0]["agent"] == "order-intake"
    assert result["headers"]["x-total-count"] == "1"


def test_rebind_takes_effect_with_no_deploy(
    as_caller, vp, dsql, publisher, secrets_client
) -> None:
    """The spec scenario: rebinding order-intake from reasoning to fast — the
    next resolution returns fast's configuration, the rebind is audited
    (old + new profile names) and announced; no redeploy occurred."""
    as_caller(ADMIN)
    secrets_client.secrets[VALID_ARN] = "sk-test-value"
    _create_profile(dsql, "reasoning")
    _create_profile(
        dsql,
        "fast",
        provider="anthropic",
        baseUrl="https://api.anthropic.com",
        modelId="claude-3-5-haiku",
    )
    binding = _create_binding(dsql, "order-intake", "reasoning")

    # The runtime's lookup: binding → resolution returns reasoning.
    resolved = router.handler(
        make_api_event(method="GET", path=f"{BASE}/modelProfileResolution/reasoning"),
        None,
    )
    assert _body(resolved)["profileName"] == "reasoning"

    # Rebind.
    result = router.handler(
        make_api_event(
            method="PATCH",
            path=f"{BASE}/agentModelBinding/{binding['id']}",
            headers={"Idempotency-Key": "key-rebind"},
            body={"profileName": "fast"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    rebound = _body(result)
    assert rebound["profileName"] == "fast"
    assert rebound["agent"] == "order-intake"  # the agent is immutable

    # The audit records old + new profile names.
    audit_row = dsql.tables["model_registry_audit"][-1]
    assert audit_row["action"] == "binding.rebind"
    assert {"field": "profileName", "oldValue": "reasoning", "newValue": "fast"} in (
        audit_row["changed_fields"]
    )

    # The event announces the rebind.
    envelope = publisher.published[-1]
    body = envelope["data"]["event"]["agentModelBinding"]
    assert body["changeType"] == "rebound"
    assert body["previousProfileName"] == "reasoning"
    assert body["profileName"] == "fast"

    # The runtime's next lookup resolves the NEW profile — no deploy.
    lookup = router.handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/agentModelBinding",
            query_string="agent=order-intake",
        ),
        None,
    )
    assert _body(lookup)[0]["profileName"] == "fast"
    resolved = router.handler(
        make_api_event(method="GET", path=f"{BASE}/modelProfileResolution/fast"),
        None,
    )
    assert _body(resolved)["profileName"] == "fast"


def test_rebind_to_nonexistent_profile_is_400(as_caller, vp, dsql) -> None:
    as_caller(ADMIN)
    _create_profile(dsql)
    binding = _create_binding(dsql, "order-intake", "reasoning")
    result = router.handler(
        make_api_event(
            method="PATCH",
            path=f"{BASE}/agentModelBinding/{binding['id']}",
            headers={"Idempotency-Key": "key-rebind-bad"},
            body={"profileName": "turbo"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert "turbo" in (_body(result)["message"] or "")


def test_rebind_cannot_change_agent(as_caller, vp, dsql) -> None:
    """T-5: the ``agent`` is immutable on a binding PATCH."""
    as_caller(ADMIN)
    _create_profile(dsql)
    binding = _create_binding(dsql, "order-intake", "reasoning")
    result = router.handler(
        make_api_event(
            method="PATCH",
            path=f"{BASE}/agentModelBinding/{binding['id']}",
            headers={"Idempotency-Key": "key-agent-imm"},
            body={"agent": "catalog-design", "profileName": "reasoning"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert "agent" in (_body(result)["message"] or "")


def test_delete_binding(as_caller, vp, dsql, publisher) -> None:
    as_caller(ADMIN)
    _create_profile(dsql)
    binding = _create_binding(dsql, "order-intake", "reasoning")
    result = router.handler(
        make_api_event(
            method="DELETE",
            path=f"{BASE}/agentModelBinding/{binding['id']}",
            headers={"Idempotency-Key": "key-del-binding"},
        ),
        None,
    )
    assert result["statusCode"] == 204
    assert not dsql.tables["model_registry_binding"]
    assert dsql.tables["model_registry_audit"][-1]["action"] == "binding.remove"
    body = publisher.published[-1]["data"]["event"]["agentModelBinding"]
    assert body["changeType"] == "removed"
    assert body["profileName"] is None


def test_get_binding_404(as_caller, vp, dsql) -> None:
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/agentModelBinding/11111111-1111-1111-1111-111111111111",
        ),
        None,
    )
    assert result["statusCode"] == 404


def test_cedar_resource_strings_match_the_identity_schema(
    as_caller, vp, dsql, secrets_client
) -> None:
    """review-code-3/test-3: the handlers' Cedar ``resource=`` strings are
    the identity-stack schema's **declared** entity types (``ModelProfile`` /
    ``AgentModelBinding`` / ``ModelRegistryAudit``) — STRICT VP validation
    would reject an undeclared type. Pinned via the recorded VP decisions."""
    as_caller(ADMIN)
    secrets_client.secrets[VALID_ARN] = "sk-test-value"
    _create_profile(dsql)
    vp.calls.clear()
    for path in (
        f"{BASE}/modelProfile",
        f"{BASE}/modelProfileResolution/reasoning",
        f"{BASE}/agentModelBinding",
        f"{BASE}/registryAuditEntry",
    ):
        result = router.handler(make_api_event(method="GET", path=path), None)
        assert result["statusCode"] == 200, (path, _body(result))
    recorded = [
        (call["action"]["actionId"], call["resource"]["entityType"])
        for call in vp.calls
    ]
    assert recorded == [
        ("readModelRegistry", "ModelProfile"),
        ("readModelRegistry", "ModelProfile"),
        ("readModelRegistry", "AgentModelBinding"),
        ("readModelRegistryAudit", "ModelRegistryAudit"),
    ]
