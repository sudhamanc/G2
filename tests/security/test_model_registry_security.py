"""Model-registry security tests (task 7.2 of add-model-registry).

The threat-model build-verify items, exercised through the **real** router
and handlers (the ``model_registry_wsgi`` contract harness), not just at the
unit level:

* **(a) R2/T-2 — the connectivity test never leaks the credential.** A
  sentinel credential appears in no log record, exception message, response or
  trace on the healthy, authentication-failure and timeout legs; the fixed
  ``reason`` and the provider error text are never echoed alongside it; the
  value is fetched exactly once and the profile record is unchanged.
* **(b) R3/T-3 — resolution returns identifiers, never a value; the admin
  gates fail closed.** Resolution/read responses contain no credential value;
  a non-admin gets 403 on every mutation/test/audit with **no side effect**
  (no provider call, no row, no event); a policy outage yields 503
  ``PolicyServiceUnavailable`` — never allow. The policy decisions are made by
  :class:`DeployedCedarSemantics`, a faithful stand-in for the **deployed**
  Cedar policy set (``infra/lib/identity-stack.ts``: ``adminFullAccess`` +
  ``name/modelRegistryRead``). A **real-Cedar-engine** verification of the
  same policy text (``cedarpy``, the Rust Cedar engine) runs when available
  (``uv run --with cedarpy pytest tests/security``) — the m-0015 lesson.
* **(c) T-4 — the SSRF guard rejects before any connect.** A ``baseUrl`` at
  the cloud-metadata address (169.254.169.254), an RFC1918 address and
  loopback are rejected **before** the transport is reached.
* **(d) T-5 — immutability.** PATCH cannot set ``name``/``state`` (profile) or
  ``agent`` (binding); unknown fields are 400.
* **(e) T-6 — the outbox guard fails closed.** A credential-shaped envelope
  is rejected (``SecretLeakError``) and no row is stored; a
  ``secretReference`` rotation records the old/new **reference identifiers**
  in the audit trail and never a value.
* **(f) T-12 — no duplicate records, no double publish.** A duplicate create
  is 409 and stores no second record; the aborted transaction publishes
  nothing.
* **(g) T-11 — correlation propagation.** The request's correlation id is
  echoed on the response, carried into the audit row and into the published
  envelope's ``correlationid`` extension.

Run (from the repository root)::

    uv run pytest tests/security/test_model_registry_security.py -q

The real-Cedar-engine policy verification additionally runs with::

    uv run --with cedarpy pytest tests/security/test_model_registry_security.py -q
"""

from __future__ import annotations

import json
import logging
import re
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]

# Make the contract harness (and the service it drives) importable. The
# harness installs the caller injection and the fakes at import.
sys.path.insert(0, str(ROOT / "tests" / "contract"))

# The harness import MUST come first: it inserts the service source path and
# sets the env the handlers read at import (its module docstring) — so the
# block is deliberately NOT isort-ordered (I001 suppressed).
from model_registry_wsgi import (  # noqa: I001
    ADMIN_CALLER,
    CLIENT_CALLER,
    FAST_ID,
    NONADMIN_CALLER,
    REASONING_ID,
    REASONING_SECRET,
    call,
    caller_injection,
    dsql,
    probe_transport,
    published_envelopes,
    reset_harness,
    secrets_client,
    set_caller,
    set_policy,
)
from galaxy_common.policy import IsAuthorizedResult
from galaxy_common.secrets import SecretLeakError

from model_registry import deps, events

BASE = "/tmf-api/modelRegistryManagement/v1"
PROFILES = f"{BASE}/modelProfile"
RESOLUTION = f"{BASE}/modelProfileResolution"
BINDINGS = f"{BASE}/agentModelBinding"
AUDIT = f"{BASE}/registryAuditEntry"

#: The sentinel credential values the fake Secrets Manager holds (the harness
#: seeds them). They must never appear in a log record, response body, audit
#: entry, event envelope or exception message (R2/T-2, T-6).
SENTINELS = (
    "sk-REASONING-SENTINEL-DO-NOT-LEAK",
    "sk-FAST-SENTINEL-DO-NOT-LEAK",
    "sk-OFF-SENTINEL-DO-NOT-LEAK",
)

#: A valid create payload for the harness's admin caller.
VALID_CREATE = {
    "name": "security-profile",
    "provider": "openai",
    "baseUrl": "https://api.openai.com/v1",
    "modelId": "gpt-4o",
    "authType": "apiKey",
    "secretReference": "arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-sec-a1b2c3",
    "timeoutSeconds": 60,
    "maxTokens": 4096,
}


@pytest.fixture(autouse=True)
def _clean_harness() -> Any:
    reset_harness()
    set_caller(ADMIN_CALLER)
    yield


@pytest.fixture(autouse=True)
def _model_registry_caller_active() -> Any:
    """Keep the model-registry caller injection active for every test — the
    last-imported harness would otherwise win process-wide and inject the
    wrong principal (the m-0200 lesson; the service-ordering precedent)."""
    with caller_injection():
        yield


def _assert_no_sentinel(*blobs: Any) -> None:
    rendered = " ".join(str(blob) for blob in blobs)
    for sentinel in SENTINELS:
        assert sentinel not in rendered, f"credential value leaked: {sentinel}"


def _model_registry_tables() -> dict[str, list[dict[str, Any]]]:
    """A snapshot of the model-registry tables (the side-effect baseline)."""
    conn = dsql()
    return {
        table: [dict(row) for row in rows]
        for table, rows in conn.tables.items()
        if table.startswith("model_registry_")
    }


# ===========================================================================
# A faithful stand-in for the DEPLOYED Cedar policy set
# ===========================================================================


class DeployedCedarSemantics:
    """Policy client evaluating the **deployed** Cedar policy semantics.

    Mirrors the two statements that decide model-registry access
    (``infra/lib/identity-stack.ts``):

    - ``adminFullAccess``: ``permit(principal, action, resource) when
      { principal is User && principal.roles.contains("admin") }`` — an admin
      **User** permits everything;
    - ``name/modelRegistryRead``: ``permit(principal, action ==
      GalaxyIdentity::Action::"readModelRegistry", resource)`` — ANY
      authenticated ``User`` or ``Client`` (the D11/R3 grant; the narrowing
      option was recorded not taken).

    The four admin actions (``manageModelProfile``,
    ``manageAgentModelBinding``, ``testModelProfile``,
    ``readModelRegistryAudit``) get NO dedicated permit: they ride the
    adminFullAccess blanket, so a non-admin user and **every Client principal**
    deny → 403, fail closed.
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def is_authorized(
        self,
        *,
        policy_store_id: str,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> IsAuthorizedResult:
        self.calls.append(
            {
                "principal": principal,
                "action": action,
                "resource": resource,
                "context": context,
                "entities": entities,
            }
        )
        kind = str(principal.get("entityType"))
        action_id = str(action.get("actionId"))
        roles: set[str] = set()
        if kind == "User" and entities:
            attributes = entities[0].get("attributes") or {}
            roles = {
                str(entry.get("string"))
                for entry in (attributes.get("roles") or {}).get("set", [])
                if isinstance(entry, dict)
            }
        # adminFullAccess: an admin User permits everything.
        if kind == "User" and "admin" in roles:
            return IsAuthorizedResult(decision="ALLOW")
        # name/modelRegistryRead: any authenticated User or Client.
        if action_id == "readModelRegistry" and kind in ("User", "Client"):
            return IsAuthorizedResult(decision="ALLOW")
        # Everything else: implicit deny (fail closed).
        return IsAuthorizedResult(decision="IMPLICIT_DENY")


def _install_deployed_cedar() -> DeployedCedarSemantics:
    client = DeployedCedarSemantics()
    deps.set_vp_client(client)
    return client


# ===========================================================================
# (a) R2/T-2 — the connectivity test never leaks the credential
# ===========================================================================


def test_r2_connectivity_test_never_leaks_the_credential(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The healthy leg: the sentinel credential appears in no log record,
    response body or trace; it is fetched exactly once; the profile record is
    unchanged."""
    caplog.set_level(logging.DEBUG)
    before = call("GET", f"{PROFILES}/{REASONING_ID}").body
    result = call("POST", f"{PROFILES}/{REASONING_ID}/test")
    assert result.status == 200, result.body
    assert result.body["status"] == "healthy"
    _assert_no_sentinel(result.body, result.headers, caplog.text)
    assert secrets_client().value_calls == [REASONING_SECRET], (
        "the value is fetched exactly once (bounded in-memory use)"
    )
    after = call("GET", f"{PROFILES}/{REASONING_ID}").body
    assert after == before, "the profile record is unchanged"


def test_r2_provider_failure_reason_never_echoed_with_credential(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The failure legs: a transport failure yields the fixed reason
    ``unreachable`` and a timeout yields ``timeout`` — the provider error text
    (which here deliberately carries the sentinel) is never echoed, and the
    credential appears in neither the response nor any log record."""
    caplog.set_level(logging.DEBUG)

    def fail_unreachable(method: str, url: str, headers: dict[str, str], timeout: float) -> int:
        # A hostile provider whose "error text" carries the credential — it
        # must never be echoed.
        raise OSError(
            "401 invalid_api_key: token sk-REASONING-SENTINEL-DO-NOT-LEAK rejected"
        )

    deps.set_transport(fail_unreachable)
    result = call("POST", f"{PROFILES}/{REASONING_ID}/test")
    assert result.status == 200, result.body
    assert result.body["status"] == "unhealthy"
    assert result.body["reason"] == "unreachable"
    _assert_no_sentinel(result.body, caplog.text)

    # The timeout leg: the fixed reason, no echo.
    def fail_timeout(method: str, url: str, headers: dict[str, str], timeout: float) -> int:
        raise TimeoutError()

    deps.set_transport(fail_timeout)
    result = call("POST", f"{PROFILES}/{REASONING_ID}/test")
    assert result.status == 200
    assert result.body["status"] == "unhealthy"
    assert result.body["reason"] == "timeout"
    _assert_no_sentinel(result.body, caplog.text)


def test_r2_authentication_failed_reason_on_401_status() -> None:
    """A 401 provider status yields ``authenticationFailed`` (the fixed
    reason) — never the provider's error text, never the credential."""

    def return_401(method: str, url: str, headers: dict[str, str], timeout: float) -> int:
        return 401

    deps.set_transport(return_401)
    result = call("POST", f"{PROFILES}/{REASONING_ID}/test")
    assert result.status == 200
    assert result.body["status"] == "unhealthy"
    assert result.body["reason"] == "authenticationFailed"
    _assert_no_sentinel(result.body)


# ===========================================================================
# (b) R3/T-3 — identifiers only; the admin gates fail closed
# ===========================================================================


def test_r3_resolution_and_reads_never_return_a_credential_value() -> None:
    """Resolution, get and list responses carry the secret **reference** and
    never a value."""
    resolved = call("GET", f"{RESOLUTION}/reasoning")
    assert resolved.status == 200
    _assert_no_sentinel(resolved.body)
    fetched = call("GET", f"{PROFILES}/{REASONING_ID}")
    assert fetched.status == 200
    _assert_no_sentinel(fetched.body)
    listed = call("GET", PROFILES)
    assert listed.status == 200
    _assert_no_sentinel(listed.body)


def test_r3_non_admin_mutations_are_403_with_no_side_effect() -> None:
    """Every admin-gated operation refuses a non-admin with a TMF-shaped 403
    and **no side effect**: no provider call, no row change, no event, no
    audit entry (the deployed Cedar semantics decide)."""
    _install_deployed_cedar()
    set_caller(NONADMIN_CALLER)
    baseline = _model_registry_tables()
    envelopes_before = len(published_envelopes())
    provider_calls_before = len(probe_transport().calls)

    gated = [
        ("POST", PROFILES, VALID_CREATE),
        ("PATCH", f"{PROFILES}/{REASONING_ID}", {"modelId": "model-b"}),
        ("DELETE", f"{PROFILES}/{REASONING_ID}", None),
        ("POST", f"{PROFILES}/{REASONING_ID}/activate", None),
        ("POST", f"{PROFILES}/{REASONING_ID}/deactivate", None),
        ("POST", f"{PROFILES}/{REASONING_ID}/test", None),
        ("POST", BINDINGS, {"agent": "sneaky-agent", "profileName": "reasoning"}),
        (
            "PATCH",
            f"{BINDINGS}/4d8e2b1a-0000-4000-8000-000000000001",
            {"profileName": "fast"},
        ),
        ("DELETE", f"{BINDINGS}/4d8e2b1a-0000-4000-8000-000000000001", None),
        ("GET", AUDIT, None),
        ("GET", f"{AUDIT}/7a6b5c4d-0000-4000-8000-000000000001", None),
    ]
    for method, path, body in gated:
        headers = {"Idempotency-Key": "key-nonadmin"} if method != "GET" else {}
        result = call(method, path, headers=headers, json_body=body)
        assert result.status == 403, f"{method} {path}: {result.status} {result.body}"
        assert isinstance(result.body, dict)
        assert result.body.get("code") and result.body.get("reason")

    # No side effect anywhere.
    assert _model_registry_tables() == baseline, "no row changed"
    assert len(published_envelopes()) == envelopes_before, "no event published"
    assert len(probe_transport().calls) == provider_calls_before, (
        "no provider call was made"
    )
    assert secrets_client().value_calls == [], "the secret was never fetched"


def test_r3_client_principal_reads_allowed_manage_denied() -> None:
    """The deployed Cedar: a Client principal passes ``readModelRegistry``
    (the D11/R3 any-authenticated grant) but denies on every admin action."""
    _install_deployed_cedar()
    set_caller(CLIENT_CALLER)
    assert call("GET", PROFILES).status == 200
    assert call("GET", f"{RESOLUTION}/reasoning").status == 200
    assert call("GET", BINDINGS).status == 200
    denied = call(
        "POST",
        PROFILES,
        headers={"Idempotency-Key": "key-client-create"},
        json_body={**VALID_CREATE, "name": "client-profile"},
    )
    assert denied.status == 403
    assert call("GET", AUDIT).status == 403


def test_r3_admin_passes_every_gate_under_deployed_cedar() -> None:
    """The admin User permits everything under the deployed semantics."""
    _install_deployed_cedar()
    created = call(
        "POST",
        PROFILES,
        headers={"Idempotency-Key": "key-admin-create"},
        json_body=VALID_CREATE,
    )
    assert created.status == 201
    assert call("GET", AUDIT).status == 200
    assert call("POST", f"{PROFILES}/{FAST_ID}/test").status == 200


def test_r3_policy_outage_fails_closed_503_never_allow() -> None:
    """A policy outage yields 503 ``PolicyServiceUnavailable`` on the gated
    operations — never an allow."""
    set_policy(raises=RuntimeError("VP timeout"))
    for method, path, body in (
        ("POST", PROFILES, VALID_CREATE),
        ("POST", f"{PROFILES}/{REASONING_ID}/test", None),
        ("GET", AUDIT, None),
    ):
        headers = {"Idempotency-Key": "key-vp-out"} if method != "GET" else {}
        result = call(method, path, headers=headers, json_body=body)
        assert result.status == 503, f"{method} {path}: {result.status}"
        assert result.body.get("reason") == "PolicyServiceUnavailable"
    # And nothing was stored or probed.
    assert dsql().tables.get("model_registry_profile") is not None
    names = [row["name"] for row in dsql().tables["model_registry_profile"]]
    assert "security-profile" not in names
    assert probe_transport().calls == []


# ===========================================================================
# (c) T-4 — the SSRF guard rejects before any connect
# ===========================================================================


@pytest.mark.parametrize(
    "blocked_ip",
    [
        "169.254.169.254",  # the cloud-metadata address
        "10.0.0.5",  # RFC1918
        "192.168.1.10",  # RFC1918
        "127.0.0.1",  # loopback
    ],
)
def test_c_ssrf_blocked_addresses_rejected_before_connect(blocked_ip: str) -> None:
    """A ``baseUrl`` resolving to a blocked range is rejected **before** the
    transport is reached (the probe never connects)."""

    def blocked_resolver(_host: str, _port: int) -> list[tuple[Any, ...]]:
        return [(2, 1, 6, "", (blocked_ip, 0))]

    deps.set_resolver(blocked_resolver)
    result = call("POST", f"{PROFILES}/{REASONING_ID}/test")
    assert result.status == 200, result.body
    assert result.body["status"] == "unhealthy"
    assert result.body["reason"] == "unreachable"
    assert probe_transport().calls == [], "the transport was never reached"
    _assert_no_sentinel(result.body)


def test_c_ssrf_literal_metadata_url_rejected_before_connect() -> None:
    """The literal metadata URL is rejected even before resolution — the URL
    parse/IP validation runs first (the real resolver: a literal IP needs no
    DNS, so the seam is removed — a fake public resolver would mask it)."""
    deps.set_resolver(None)
    result = call(
        "PATCH",
        f"{PROFILES}/{REASONING_ID}",
        headers={"Idempotency-Key": "key-ssrf"},
        json_body={"baseUrl": "https://169.254.169.254/latest/meta-data"},
        content_type="application/merge-patch+json",
    )
    assert result.status == 200, result.body
    result = call("POST", f"{PROFILES}/{REASONING_ID}/test")
    assert result.body["status"] == "unhealthy"
    assert result.body["reason"] == "unreachable"
    assert probe_transport().calls == []


# ===========================================================================
# (d) T-5 — immutability
# ===========================================================================


def test_d_patch_cannot_set_immutable_fields_or_unknown_keys() -> None:
    """``name``/``state`` are immutable on a profile PATCH and ``agent`` on a
    binding PATCH; unknown fields are 400 — the records are unchanged."""
    for field, value in (("name", "hijacked"), ("state", "inactive")):
        result = call(
            "PATCH",
            f"{PROFILES}/{REASONING_ID}",
            headers={"Idempotency-Key": f"key-t5-{field}"},
            json_body={field: value},
            content_type="application/merge-patch+json",
        )
        assert result.status == 400
    unknown = call(
        "PATCH",
        f"{PROFILES}/{REASONING_ID}",
        headers={"Idempotency-Key": "key-t5-unknown"},
        json_body={"injected": True},
        content_type="application/merge-patch+json",
    )
    assert unknown.status == 400
    agent = call(
        "PATCH",
        f"{BINDINGS}/4d8e2b1a-0000-4000-8000-000000000001",
        headers={"Idempotency-Key": "key-t5-agent"},
        json_body={"agent": "hijacked", "profileName": "reasoning"},
        content_type="application/merge-patch+json",
    )
    assert agent.status == 400
    assert "agent" in agent.body["message"]
    fetched = call("GET", f"{PROFILES}/{REASONING_ID}").body
    assert fetched["name"] == "reasoning"
    assert fetched["state"] == "active"
    binding = call(
        "GET", f"{BINDINGS}/4d8e2b1a-0000-4000-8000-000000000001"
    ).body
    assert binding["agent"] == "order-intake"


# ===========================================================================
# (e) T-6 — the outbox guard fails closed; audit records identifiers only
# ===========================================================================


def test_e_credential_shaped_envelope_is_rejected_fail_closed() -> None:
    """A credential-shaped value in the event body makes ``assert_no_secrets``
    reject the FULL envelope before the outbox row is written (fail closed)."""
    conn = dsql()
    poisoned = {
        "id": "11111111-1111-1111-1111-111111111111",
        "name": "token=hunter2abcdef",
        "state": "active",
    }
    with pytest.raises(SecretLeakError):
        events.write_profile_event(
            conn,
            row=poisoned,
            change_type="created",
            actor="user-admin",
            correlation_id="corr-leak",
        )
    assert not conn.tables.get("model_registry_outbox"), "no row is stored"


def test_e_secret_reference_rotation_records_identifiers_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Rotating the ``secretReference`` records the old and new **reference
    identifiers** in the audit trail — never a credential value."""
    caplog.set_level(logging.DEBUG)
    new_reference = "arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-rotated-z9y8x7"
    result = call(
        "PATCH",
        f"{PROFILES}/{REASONING_ID}",
        headers={"Idempotency-Key": "key-rotate"},
        json_body={"secretReference": new_reference},
        content_type="application/merge-patch+json",
    )
    assert result.status == 200, result.body
    assert result.body["secretReference"] == new_reference
    audit = call("GET", f"{AUDIT}?targetType=modelProfile&targetId={REASONING_ID}&action=profile.update")
    assert audit.status == 200
    entry = audit.body[0]
    changed = {item["field"]: item for item in entry["changedFields"]}
    assert changed["secretReference"]["oldValue"] == REASONING_SECRET
    assert changed["secretReference"]["newValue"] == new_reference
    _assert_no_sentinel(entry, caplog.text)
    # The old secret's value is never returned anywhere.
    resolved = call("GET", f"{RESOLUTION}/reasoning")
    _assert_no_sentinel(resolved.body)


# ===========================================================================
# (f) T-12 — no duplicate records, no double publish
# ===========================================================================


def test_f_duplicate_create_is_409_and_stores_no_second_record() -> None:
    """The natural-key unique constraint: a duplicate create is 409 naming
    the existing profile; no second record and no second event."""
    first = call(
        "POST",
        PROFILES,
        headers={"Idempotency-Key": "key-dup-1"},
        json_body={**VALID_CREATE, "name": "reasoning"},
    )
    assert first.status == 409
    assert "reasoning" in first.body["message"]
    assert len(dsql().tables["model_registry_profile"]) == 4
    assert published_envelopes() == [], "the aborted transaction published nothing"


def test_f_aborted_transaction_never_double_publishes() -> None:
    """A committed mutation publishes exactly one event; a refused duplicate
    publishes nothing more."""
    created = call(
        "POST",
        PROFILES,
        headers={"Idempotency-Key": "key-once"},
        json_body={**VALID_CREATE, "name": "once-only"},
    )
    assert created.status == 201
    assert len(published_envelopes()) == 1
    duplicate = call(
        "POST",
        PROFILES,
        headers={"Idempotency-Key": "key-once-2"},
        json_body={**VALID_CREATE, "name": "once-only"},
    )
    assert duplicate.status == 409
    assert len(published_envelopes()) == 1, "no second event"


# ===========================================================================
# (g) T-11 — correlation propagation
# ===========================================================================


def test_g_correlation_id_propagates_http_events_and_audit() -> None:
    """The request's correlation id is echoed on the response, carried into
    the audit row and into the published envelope's ``correlationid``."""
    correlation = "corr-security-42"
    created = call(
        "POST",
        PROFILES,
        headers={
            "Idempotency-Key": "key-corr",
            "X-Correlation-Id": correlation,
        },
        json_body=VALID_CREATE,
    )
    assert created.status == 201
    assert created.headers.get("x-correlation-id") == correlation
    audit = call("GET", f"{AUDIT}?action=profile.create")
    assert audit.status == 200
    entry = next(
        item for item in audit.body if item["targetName"] == VALID_CREATE["name"]
    )
    assert entry["correlationId"] == correlation
    envelopes = published_envelopes()
    assert len(envelopes) == 1
    assert envelopes[0]["correlationid"] == correlation
    assert "orderid" not in envelopes[0]


# ===========================================================================
# The real-Cedar-engine verification (m-0015 lesson)
# ===========================================================================

#: The deployed policy text (``infra/lib/identity-stack.ts``): the
#: ``adminFullAccess`` blanket + ``name/modelRegistryRead``.
_DEPLOYED_POLICY_TEXT = """
permit(principal, action, resource) when { principal is User && principal.roles.contains("admin") };
permit(principal, action == GalaxyIdentity::Action::"readModelRegistry", resource);
"""

#: The action context the delivered ``authorize`` helper passes (always
#: ``assignedCustomers``), declared for every action so cedarpy accepts the
#: context on each request.
_MODEL_REGISTRY_ACTION_CONTEXT = {
    "type": "Record",
    "attributes": {
        "assignedCustomers": {"type": "Set", "element": {"type": "String"}},
    },
}

_CEDAR_SCHEMA = {
    "GalaxyIdentity": {
        "entityTypes": {
            "User": {
                "shape": {
                    "type": "Record",
                    "attributes": {
                        "roles": {"type": "Set", "element": {"type": "String"}}
                    },
                }
            },
            "Client": {"shape": {"type": "Record", "attributes": {}}},
            "ModelProfile": {"shape": {"type": "Record", "attributes": {}}},
            "ModelRegistry": {"shape": {"type": "Record", "attributes": {}}},
            "AgentModelBinding": {"shape": {"type": "Record", "attributes": {}}},
            "RegistryAudit": {"shape": {"type": "Record", "attributes": {}}},
        },
        "actions": {
            # The resource types are the ones the delivered service passes
            # (``resource=`` strings in profiles/resolution/bindings/audit).
            "readModelRegistry": {
                "appliesTo": {
                    "principalTypes": ["User", "Client"],
                    "resourceTypes": ["ModelProfile", "ModelRegistry", "AgentModelBinding"],
                    "context": _MODEL_REGISTRY_ACTION_CONTEXT,
                }
            },
            "manageModelProfile": {
                "appliesTo": {
                    "principalTypes": ["User"],
                    "resourceTypes": ["ModelProfile"],
                    "context": _MODEL_REGISTRY_ACTION_CONTEXT,
                }
            },
            "manageAgentModelBinding": {
                "appliesTo": {
                    "principalTypes": ["User"],
                    "resourceTypes": ["AgentModelBinding"],
                    "context": _MODEL_REGISTRY_ACTION_CONTEXT,
                }
            },
            "testModelProfile": {
                "appliesTo": {
                    "principalTypes": ["User"],
                    "resourceTypes": ["ModelProfile"],
                    "context": _MODEL_REGISTRY_ACTION_CONTEXT,
                }
            },
            "readModelRegistryAudit": {
                "appliesTo": {
                    "principalTypes": ["User"],
                    "resourceTypes": ["RegistryAudit"],
                    "context": _MODEL_REGISTRY_ACTION_CONTEXT,
                }
            },
        },
    }
}

#: ``(principal_type, principal_id, roles, action, expected)`` — the decision
#: matrix the deployed policy set must produce.
_CEDAR_MATRIX = [
    ("User", "admin-1", ["admin"], "readModelRegistry", "ALLOW"),
    ("User", "admin-1", ["admin"], "manageModelProfile", "ALLOW"),
    ("User", "admin-1", ["admin"], "manageAgentModelBinding", "ALLOW"),
    ("User", "admin-1", ["admin"], "testModelProfile", "ALLOW"),
    ("User", "admin-1", ["admin"], "readModelRegistryAudit", "ALLOW"),
    ("User", "plain-1", ["viewer"], "readModelRegistry", "ALLOW"),
    ("User", "plain-1", ["viewer"], "manageModelProfile", "DENY"),
    ("User", "plain-1", ["viewer"], "manageAgentModelBinding", "DENY"),
    ("User", "plain-1", ["viewer"], "testModelProfile", "DENY"),
    ("User", "plain-1", ["viewer"], "readModelRegistryAudit", "DENY"),
    ("Client", "client-agent-runtime", [], "readModelRegistry", "ALLOW"),
    ("Client", "client-agent-runtime", [], "manageModelProfile", "DENY"),
    ("Client", "client-agent-runtime", [], "manageAgentModelBinding", "DENY"),
    ("Client", "client-agent-runtime", [], "testModelProfile", "DENY"),
    ("Client", "client-agent-runtime", [], "readModelRegistryAudit", "DENY"),
]


def _cedarpy():
    """Import cedarpy (the Rust Cedar engine) or None when absent."""
    try:
        import cedarpy

        return cedarpy
    except ImportError:
        return None


def _build_cedar_engine():
    """Build the real-Cedar engine handles for the deployed policy set.

    Returns ``(policy_set, schema, entities)`` or raises. The policy text needs
    one semantics-preserving rewrite for cedarpy's standalone parser: bare
    ``User`` references are namespace-qualified to ``GalaxyIdentity::User``.
    """
    from cedarpy import Entities, PolicySet, Schema

    text = re.sub(r"(?<!:)\bUser\b", "GalaxyIdentity::User", _DEPLOYED_POLICY_TEXT)
    policy_set = PolicySet.from_str(text)
    schema = Schema.from_json_str(json.dumps(_CEDAR_SCHEMA))
    entities = [
        {
            "uid": {"__entity": {"type": "GalaxyIdentity::User", "id": "admin-1"}},
            "attrs": {"roles": ["admin"]},
            "parents": [],
        },
        {
            "uid": {"__entity": {"type": "GalaxyIdentity::User", "id": "plain-1"}},
            "attrs": {"roles": ["viewer"]},
            "parents": [],
        },
        {
            "uid": {
                "__entity": {
                    "type": "GalaxyIdentity::Client",
                    "id": "client-agent-runtime",
                }
            },
            "attrs": {},
            "parents": [],
        },
    ]
    entity_handles = Entities.from_json_str(json.dumps(entities), schema)
    return policy_set, schema, entity_handles


@pytest.mark.skipif(_cedarpy() is None, reason="cedarpy not installed (uv run --with cedarpy)")
def test_real_cedar_engine_decides_the_deployed_matrix() -> None:
    """The m-0015 lesson: the **real** Rust Cedar engine decides the deployed
    policy text exactly as :class:`DeployedCedarSemantics` models it — admin
    Users permit everything; any authenticated principal reads; every Client
    and non-admin User denies on the four admin actions."""
    from cedarpy import is_authorized

    policy_set, schema, entities = _build_cedar_engine()
    resource_for_action = {
        "readModelRegistry": "ModelRegistry",
        "manageModelProfile": "ModelProfile",
        "manageAgentModelBinding": "AgentModelBinding",
        "testModelProfile": "ModelProfile",
        "readModelRegistryAudit": "RegistryAudit",
    }
    for principal_type, principal_id, roles, action, expected in _CEDAR_MATRIX:
        request = {
            "principal": f'GalaxyIdentity::{principal_type}::"{principal_id}"',
            "action": f'GalaxyIdentity::Action::"{action}"',
            "resource": f'GalaxyIdentity::{resource_for_action[action]}::"r1"',
            "context": {"assignedCustomers": []},
        }
        decision = is_authorized(request, policy_set, entities, schema).decision
        # cedarpy returns a ``Decision`` enum (``Decision.Allow``); normalise
        # to the bare name and compare against the matrix's ALLOW/DENY. A
        # ``NoDecision`` (no applicable policy — the implicit deny) is the
        # fail-closed DENY the matrix expects.
        actual = str(getattr(decision, "name", decision)).upper()
        if actual == "NODECISION":
            actual = "DENY"
        assert actual == expected, (
            f"{principal_type} {principal_id} {roles} × {action}: "
            f"expected {expected}, got {actual}"
        )


def test_cedar_policy_text_matches_the_stack() -> None:
    """Guard against drift: the policy statements mirrored in this module must
    match the ones the identity stack deploys (``adminFullAccess`` +
    ``name/modelRegistryRead``). If the stack changes a statement, this test
    fails and the mirror must be updated."""
    stack = (ROOT / "infra" / "lib" / "identity-stack.ts").read_text()
    fragments = [
        'principal.roles.contains("admin")',
        'action == GalaxyIdentity::Action::"readModelRegistry"',
    ]
    for fragment in fragments:
        assert fragment in stack, (
            f"the deployed policy set drifted — {fragment!r} is no longer in "
            "infra/lib/identity-stack.ts; update _DEPLOYED_POLICY_TEXT"
        )