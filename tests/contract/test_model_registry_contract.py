"""Contract test: the model-registry API vs contracts/openapi/model-registry.yaml.

Task 7.1 of add-model-registry. Schemathesis drives the real
``model_registry.router.handler`` (via the WSGI adapter in
``model_registry_wsgi.py``) with generated requests and validates every
response against the OpenAPI contract: status-code conformance, content type,
TMF ``Error`` bodies, the ``ModelProfile`` / ``ModelProfileResolution`` /
``ModelProfileTestResult`` / ``AgentModelBinding`` / ``RegistryAuditEntry``
resource schemas, the TMF630 conventions (``offset``/``limit`` paging with
``X-Total-Count`` / ``X-Result-Count``, ``fields=`` selection, the required
``Idempotency-Key`` on the state-changing commands — and its documented
**absence** on ``testModelProfile``, the side-effect-free probe) and the
closed command payloads (``additionalProperties: false`` — T-1/T-5).

The harness runs a **healthy admin** configuration (see
``model_registry_wsgi.py``): a verified admin caller is injected in place of
JWT verification and the policy client returns ``ALLOW`` by default. The
paths that are therefore **unreachable in this harness** — and covered by the
unit and security suites instead — are:

- **401** (tampered / expired / wrong-audience / ID-token): the harness
  answers a *missing* bearer token with the TMF 401 ``MissingToken`` (the
  deployed behaviour, exercised here and in the explicit shape test below),
  but the token's content is not verified.
  ``packages/py-common/tests/test_auth.py`` and ``test_handler.py`` cover the
  rest; ``services/model-registry/tests/test_router.py``
  (``test_unauthenticated_access_is_401_tmf_shape``) covers the router wiring;
- **403 / 503** (policy deny / policy service unavailable): the explicit
  shape tests below script the policy fake (``set_policy``) and assert the
  TMF shapes through the real router; the **real-Cedar** verification of the
  deployed policy set (``name/modelRegistryRead`` + the adminFullAccess
  blanket) is ``tests/security/test_model_registry_security.py``;
- **non-admin reads**: the harness caller is an admin by default; the
  any-authenticated read/resolution legs are explicit tests below and the
  security suite.

The explicit (non-Schemathesis) tests below pin the deterministic shapes the
generated cases cannot guarantee: every error status (400/401/403/404/409/503),
the closed command payloads (T-1/T-5 mass-assignment keys → 400 naming the
key), the PATCH immutability rules (``name``/``state``/``agent``), the
required ``Idempotency-Key`` (``MissingIdempotencyKey``) and its documented
absence on ``testModelProfile``, the paging headers, ``fields=`` allow-lists,
the resolution result shape and its three distinguishable failures, the
duplicate-name/agent conflicts, the delete protection, the rebind leg and the
correlation-id substitution rule (m-0139). Each maps to a spec-delta scenario
or a threat-model mitigation (see factory/test-report.md).

Run (from the repository root; schemathesis is provided ephemerally so the
committed lockfiles stay untouched)::

    uv run --with schemathesis pytest tests/contract/test_model_registry_contract.py -q

After the dev deployment (task 9.1) the same contract can be exercised
against the deployed endpoint::

    uv run --with schemathesis schemathesis run contracts/openapi/model-registry.yaml \
        --url "$(node -e 'const o=require("./infra/cdk-outputs.dev.json");console.log(o["Galaxy-dev-ModelRegistry"]["ApiEndpoint"])')" \
        --checks all --header "Authorization=Bearer $TOKEN"
"""

from __future__ import annotations

import pytest

schemathesis = pytest.importorskip(
    "schemathesis",
    reason="contract tests need schemathesis: uv run --with schemathesis pytest tests/contract",
)

from hypothesis import settings as _hypothesis_settings
from model_registry_wsgi import (
    DANGLING_ID,
    FAST_ID,
    REASONING_ID,
    app,
    call,
    caller_injection,
    probe_transport,
    published_envelopes,
    reset_harness,
    set_caller,
    set_policy,
)
from schemathesis.pytest import parametrize
from schemathesis.specs.openapi.checks import (
    ignored_auth,
    positive_data_acceptance,
    unsupported_method,
)

# test-4 (identity precedent) — deterministic case generation. Schemathesis
# drives hypothesis; with a random seed the generated cases (and therefore
# which checks fire) change on every run, which made the suite a flaky gate.
# derandomize derives the seed from the test id, database=None stops replaying
# stale stored examples, and deadline=None keeps slow generated cases from
# tripping hypothesis's timer.
_hypothesis_settings.register_profile(
    "galaxy-contract",
    derandomize=True,
    database=None,
    deadline=None,
)
_hypothesis_settings.load_profile("galaxy-contract")

BASE = "/tmf-api/modelRegistryManagement/v1"
PROFILES = f"{BASE}/modelProfile"
RESOLUTION = f"{BASE}/modelProfileResolution"
BINDINGS = f"{BASE}/agentModelBinding"
AUDIT = f"{BASE}/registryAuditEntry"

#: A valid create payload (the contract's own example shape).
VALID_CREATE = {
    "name": "reasoning",
    "provider": "openai",
    "baseUrl": "https://api.openai.com/v1",
    "modelId": "gpt-4o",
    "authType": "apiKey",
    "secretReference": "arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-new-a1b2c3",
    "timeoutSeconds": 60,
    "maxTokens": 4096,
}


@pytest.fixture(autouse=True)
def _isolate_operation_state() -> None:
    """Fresh seeded DSQL + fakes before every test (per-operation isolation —
    the identity/party-account precedent)."""
    reset_harness()


@pytest.fixture(autouse=True)
def _model_registry_caller_active() -> None:
    """Keep the model-registry caller injection active for every test — the
    last-imported harness would otherwise win process-wide and inject the
    wrong principal (the m-0200 lesson; the service-ordering precedent)."""
    with caller_injection():
        yield


# The harness serves the contract at /openapi.json (see model_registry_wsgi.py);
# from_wsgi loads the spec through the app itself.
schema = schemathesis.openapi.from_wsgi("/openapi.json", app)


@parametrize(model_registry=schema)
def test_model_registry_api_conforms_to_contract(case) -> None:
    """Every generated request must answer per the contract.

    Schemathesis validates status-code conformance, content type, the TMF
    ``Error`` schema on failure responses, and the resource schemas
    (``ModelProfile``, ``ModelProfileResolution``, ``ModelProfileTestResult``,
    ``AgentModelBinding``, ``RegistryAuditEntry``) on success responses —
    including the paging headers (``X-Total-Count`` / ``X-Result-Count``) and
    the closed command payloads (``additionalProperties: false`` — T-1/T-5: a
    generated unknown key must be answered with a declared status, never
    silently applied).

    ``unsupported_method`` is excluded: it enforces the RFC convention
    (405 + ``Allow`` header) for undeclared methods, but this platform's
    method gating lives at the router, which answers a TMF-shaped 404 for
    undeclared methods on a known route family (asserted in
    ``services/model-registry/tests/test_router.py``
    (``test_unmatched_routes_are_404``)).

    ``ignored_auth`` is excluded: it flags an API that answers 200 to an
    obviously invalid generated token. The harness injects a verified caller
    and deliberately does not verify the token's content (JWT verification is
    proven in ``packages/py-common/tests/test_auth.py``); a *missing* bearer
    token is still answered with the TMF 401 ``MissingToken`` (the deployed
    behaviour), so the negative-auth path is exercised — only the
    "accepts a garbage token" heuristic is unreachable here by design.

    ``positive_data_acceptance`` (ST202) is excluded for **every** operation
    (the party-account precedent): its premise — every schema-valid request
    is accepted — does not hold for this API. (1) The lookup operations take
    a generated ``{id}``/``{name}`` that references no seeded record, and the
    handler correctly answers a TMF 404 naming it (no reference is ever
    invented); (2) ``fields=`` is a free-form string whose allow-list the
    handler enforces (an unknown attribute is a correct 400); (3) the command
    payloads are closed and domain-validated — a schema-valid body can still
    name a nonexistent fallback profile or a duplicate natural key (correct
    400/409). The referential and domain validation is covered by the explicit
    tests below and ``services/model-registry/tests/``.
    """
    case.call_and_validate(
        excluded_checks=[unsupported_method, ignored_auth, positive_data_acceptance]
    )


# ===========================================================================
# Explicit shape tests — the deterministic pins the generated cases cannot
# guarantee (each maps to a spec scenario or threat-model mitigation).
# ===========================================================================


def _assert_tmf_error(result: object, status: int) -> None:
    assert result.status == status, (
        f"expected {status}, got {result.status}: {result.body}"
    )
    assert isinstance(result.body, dict)
    assert result.body.get("code"), "TMF Error.code must be non-empty"
    assert result.body.get("reason"), "TMF Error.reason must be non-empty"


# --- 401: unauthenticated access is rejected (spec scenario) ----------------


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", PROFILES),
        ("POST", PROFILES),
        ("GET", f"{PROFILES}/{REASONING_ID}"),
        ("PATCH", f"{PROFILES}/{REASONING_ID}"),
        ("DELETE", f"{PROFILES}/{REASONING_ID}"),
        ("POST", f"{PROFILES}/{REASONING_ID}/activate"),
        ("POST", f"{PROFILES}/{REASONING_ID}/deactivate"),
        ("POST", f"{PROFILES}/{REASONING_ID}/test"),
        ("GET", f"{RESOLUTION}/reasoning"),
        ("GET", BINDINGS),
        ("POST", BINDINGS),
        ("GET", f"{BINDINGS}/00000000-0000-4000-8000-000000000001"),
        ("PATCH", f"{BINDINGS}/00000000-0000-4000-8000-000000000001"),
        ("DELETE", f"{BINDINGS}/00000000-0000-4000-8000-000000000001"),
        ("GET", AUDIT),
        ("GET", f"{AUDIT}/00000000-0000-4000-8000-000000000001"),
    ],
)
def test_unauthenticated_request_is_rejected_with_tmf_401(
    method: str, path: str
) -> None:
    """Spec: 'Unauthenticated access is rejected' — all 16 operations answer
    401 with a TMF-shaped body and no data when no bearer token is sent."""
    result = call(method, path, headers={"Authorization": None})
    _assert_tmf_error(result, 401)
    assert result.body.get("reason") == "MissingToken"


# --- 400: closed command payloads (T-1/T-5 mass assignment) -----------------


@pytest.mark.parametrize(
    "method,path,body,content_type",
    [
        (
            "POST",
            PROFILES,
            {**VALID_CREATE, "name": "closed-1", "injected": True},
            "application/json",
        ),
        (
            "PATCH",
            f"{PROFILES}/{REASONING_ID}",
            {"modelId": "model-b", "injected": True},
            "application/merge-patch+json",
        ),
        (
            "POST",
            BINDINGS,
            {"agent": "closed-agent", "profileName": "reasoning", "injected": True},
            "application/json",
        ),
        (
            "PATCH",
            f"{BINDINGS}/00000000-0000-4000-8000-000000000001",
            {"profileName": "fast", "injected": True},
            "application/merge-patch+json",
        ),
    ],
)
def test_closed_payload_unknown_key_is_400_naming_it(
    method: str, path: str, body: dict, content_type: str
) -> None:
    """T-1/T-5: the create/update payloads are closed
    (``additionalProperties: false``) — an unknown key is rejected 400 naming
    the key, and nothing is stored."""
    headers = {"Idempotency-Key": "key-closed-1"}
    result = call(method, path, headers=headers, json_body=body, content_type=content_type)
    _assert_tmf_error(result, 400)
    assert "injected" in result.body["message"], "the message names the offending key"


# --- 400: PATCH immutability (T-5) ------------------------------------------


def test_patch_cannot_set_immutable_profile_name_or_state() -> None:
    """T-5: ``name`` and ``state`` are immutable through PATCH — each is a
    400 and the record is unchanged."""
    for field, value in (("name", "renamed"), ("state", "inactive")):
        result = call(
            "PATCH",
            f"{PROFILES}/{REASONING_ID}",
            headers={"Idempotency-Key": f"key-immutable-{field}"},
            json_body={field: value},
            content_type="application/merge-patch+json",
        )
        _assert_tmf_error(result, 400)
        assert field in result.body["message"]
    fetched = call("GET", f"{PROFILES}/{REASONING_ID}")
    assert fetched.body["name"] == "reasoning"
    assert fetched.body["state"] == "active"


def test_patch_cannot_change_binding_agent() -> None:
    """T-5: the binding's ``agent`` is immutable — a PATCH carrying it is a
    400 naming it and the binding is unchanged."""
    result = call(
        "PATCH",
        f"{BINDINGS}/4d8e2b1a-0000-4000-8000-000000000001",
        headers={"Idempotency-Key": "key-immutable-agent"},
        json_body={"agent": "other-agent", "profileName": "reasoning"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(result, 400)
    assert "agent" in result.body["message"]
    fetched = call("GET", f"{BINDINGS}/4d8e2b1a-0000-4000-8000-000000000001")
    assert fetched.body["agent"] == "order-intake"


# --- 400: required Idempotency-Key (AGENTS.md §8.2) -------------------------


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("POST", PROFILES, VALID_CREATE),
        ("PATCH", f"{PROFILES}/{REASONING_ID}", {"modelId": "model-b"}),
        ("DELETE", f"{PROFILES}/{REASONING_ID}", None),
        ("POST", f"{PROFILES}/{REASONING_ID}/activate", None),
        ("POST", f"{PROFILES}/{REASONING_ID}/deactivate", None),
        ("POST", BINDINGS, {"agent": "a2", "profileName": "reasoning"}),
        (
            "PATCH",
            f"{BINDINGS}/4d8e2b1a-0000-4000-8000-000000000001",
            {"profileName": "fast"},
        ),
        ("DELETE", f"{BINDINGS}/4d8e2b1a-0000-4000-8000-000000000001", None),
    ],
)
def test_command_without_idempotency_key_is_400(method: str, path: str, body: dict | None) -> None:
    """AGENTS.md §8.2: every state-changing command requires an
    ``Idempotency-Key`` — missing → 400 ``MissingIdempotencyKey``."""
    result = call(method, path, json_body=body)
    _assert_tmf_error(result, 400)
    assert result.body.get("reason") == "MissingIdempotencyKey"


def test_test_model_profile_needs_no_idempotency_key() -> None:
    """The contract documents the **absence** of ``Idempotency-Key`` on
    ``testModelProfile`` (a side-effect-free probe — a repeated call simply
    re-probes): the call succeeds without the header."""
    result = call("POST", f"{PROFILES}/{FAST_ID}/test")
    assert result.status == 200, result.body
    assert result.body["status"] == "healthy"


# --- 403 / 503: the scripted policy shapes ----------------------------------


def test_policy_deny_is_403_tmf_shape() -> None:
    """The contract's 403 ``Forbidden`` shape on the gated operations (the
    real-Cedar decisions are the security suite's job)."""
    set_policy(decision="EXPLICIT_DENY")
    result = call(
        "POST",
        PROFILES,
        headers={"Idempotency-Key": "key-deny"},
        json_body={**VALID_CREATE, "name": "denied-profile"},
    )
    _assert_tmf_error(result, 403)


def test_policy_unavailable_fails_closed_503() -> None:
    """The contract's 503 ``PolicyServiceUnavailable`` shape — fail closed,
    never allow."""
    set_policy(raises=RuntimeError("VP timeout"))
    result = call(
        "POST",
        PROFILES,
        headers={"Idempotency-Key": "key-vp-out"},
        json_body={**VALID_CREATE, "name": "vp-out-profile"},
    )
    _assert_tmf_error(result, 503)
    assert result.body.get("reason") == "PolicyServiceUnavailable"


# --- 200 shapes: resolution, paging headers, fields= ------------------------


def test_resolution_returns_full_runtime_configuration() -> None:
    """Spec: 'Resolution returns the full runtime configuration' — provider,
    base URL, model id, auth type, secret reference, timeout, max tokens and
    the fallback name; no credential value."""
    result = call("GET", f"{RESOLUTION}/reasoning")
    assert result.status == 200, result.body
    body = result.body
    assert body["profileName"] == "reasoning"
    assert body["provider"] == "openai"
    assert body["baseUrl"] == "https://api.openai.com/v1"
    assert body["modelId"] == "gpt-4o"
    assert body["authType"] == "apiKey"
    assert body["secretReference"].endswith("galaxy-model-reasoning-a1b2c3")
    assert body["timeoutSeconds"] == 60
    assert body["maxTokens"] == 4096
    assert body["fallbackProfileName"] == "fast"
    assert body["resolvedAt"]
    assert "SENTINEL" not in str(body), "no credential value anywhere"


def test_resolution_failure_modes_are_distinguishable() -> None:
    """Spec: 'Resolution failure modes are distinguishable' — unknown → 404
    ``ProfileNotFound``, deactivated → 409 ``ProfileDeactivated``, dangling
    secret → 409 ``SecretReferenceMissing``; each names the profile."""
    gone = call("GET", f"{RESOLUTION}/turbo")
    _assert_tmf_error(gone, 404)
    assert gone.body["reason"] == "ProfileNotFound"
    assert "turbo" in gone.body["message"]

    off = call("GET", f"{RESOLUTION}/off")
    _assert_tmf_error(off, 409)
    assert off.body["reason"] == "ProfileDeactivated"
    assert "off" in off.body["message"]

    dangling = call("GET", f"{RESOLUTION}/dangling")
    _assert_tmf_error(dangling, 409)
    assert dangling.body["reason"] == "SecretReferenceMissing"
    assert "dangling" in dangling.body["message"]
    assert "galaxy-model-gone" in dangling.body["message"]
    # No model call is attempted in any failure case.
    assert probe_transport().calls == []


def test_collection_paging_headers_and_fields_selection() -> None:
    """TMF630: ``offset``/``limit`` with ``X-Total-Count`` /
    ``X-Result-Count`` and ``fields=`` selection (identity fields always
    survive)."""
    result = call("GET", f"{PROFILES}?offset=0&limit=2&fields=name,provider")
    assert result.status == 200
    assert result.headers["x-total-count"] == "4"
    assert result.headers["x-result-count"] == "2"
    assert len(result.body) == 2
    for item in result.body:
        assert {"id", "href", "@type", "name", "provider"} <= set(item)
        assert "modelId" not in item, "only the selected attributes are returned"


def test_unknown_fields_attribute_is_400() -> None:
    """TMF630: an unknown ``fields=`` attribute is rejected 400 naming it."""
    result = call("GET", f"{PROFILES}?fields=totallyUnknown")
    _assert_tmf_error(result, 400)
    assert "totallyUnknown" in result.body["message"]


def test_profile_list_filters_state_and_provider() -> None:
    """The ``state``/``provider`` filters of the collection operation."""
    active = call("GET", f"{PROFILES}?state=active")
    assert active.status == 200
    assert active.headers["x-total-count"] == "3"
    inactive = call("GET", f"{PROFILES}?state=inactive")
    assert inactive.headers["x-total-count"] == "1"
    assert inactive.body[0]["name"] == "off"
    by_provider = call("GET", f"{PROFILES}?provider=anthropic")
    assert by_provider.headers["x-total-count"] == "1"
    assert by_provider.body[0]["name"] == "fast"


# --- 409: duplicate natural keys (T-12) -------------------------------------


def test_duplicate_profile_name_is_409_naming_the_existing() -> None:
    """Spec: 'Profile is created and retrievable by name' — the name is
    unique: a second create named ``reasoning`` is refused 409 naming the
    existing profile, and no second record is stored."""
    result = call(
        "POST",
        PROFILES,
        headers={"Idempotency-Key": "key-dup-name"},
        json_body={**VALID_CREATE, "name": "reasoning"},
    )
    _assert_tmf_error(result, 409)
    assert "reasoning" in result.body["message"]
    listed = call("GET", f"{PROFILES}?state=active")
    names = [item["name"] for item in listed.body]
    assert names.count("reasoning") == 1, "no second record is stored"


def test_duplicate_agent_binding_is_409() -> None:
    """Spec: 'Agents bind to profiles by name only' — bindings are unique per
    agent: a duplicate create for ``order-intake`` is refused 409."""
    result = call(
        "POST",
        BINDINGS,
        headers={"Idempotency-Key": "key-dup-agent"},
        json_body={"agent": "order-intake", "profileName": "fast"},
    )
    _assert_tmf_error(result, 409)
    listed = call("GET", BINDINGS)
    assert listed.headers["x-total-count"] == "1", "no second binding is stored"


# --- 409: delete protection --------------------------------------------------


def test_delete_referenced_profile_is_409_naming_the_binding() -> None:
    """Spec: 'Deleting a referenced profile is refused' — the deletion fails
    409 naming the referencing binding, and the profile still exists."""
    result = call(
        "DELETE", f"{PROFILES}/{REASONING_ID}", headers={"Idempotency-Key": "key-del-ref"}
    )
    _assert_tmf_error(result, 409)
    assert "order-intake" in result.body["message"]
    fetched = call("GET", f"{PROFILES}/{REASONING_ID}")
    assert fetched.status == 200, "the profile still exists"


def test_delete_unreferenced_profile_is_204() -> None:
    """The unreferenced delete leg: 204, no content, and the record is gone.
    (``fast`` is referenced by ``reasoning``'s fallback and ``reasoning`` by
    the binding — ``dangling`` is referenced by nothing.)"""
    result = call(
        "DELETE", f"{PROFILES}/{DANGLING_ID}", headers={"Idempotency-Key": "key-del-ok"}
    )
    assert result.status == 204, result.body
    fetched = call("GET", f"{PROFILES}/{DANGLING_ID}")
    _assert_tmf_error(fetched, 404)


# --- 400: binding referential validation ------------------------------------


def test_binding_to_nonexistent_profile_is_400_naming_it() -> None:
    """Spec: 'Binding to a nonexistent profile is refused' — the binding
    creation fails 400 naming profile ``turbo`` as not found, and no binding
    is stored."""
    result = call(
        "POST",
        BINDINGS,
        headers={"Idempotency-Key": "key-no-profile"},
        json_body={"agent": "order-intake-2", "profileName": "turbo"},
    )
    _assert_tmf_error(result, 400)
    assert "turbo" in result.body["message"]
    listed = call("GET", f"{BINDINGS}?agent=order-intake-2")
    assert listed.headers["x-total-count"] == "0", "no binding is stored"


# --- rebind: takes effect with no deploy ------------------------------------


def test_rebind_takes_effect_and_is_audited() -> None:
    """Spec: 'Rebinding an agent takes effect with no deploy' — after the
    rebind the binding reports the new profile, the audit trail records the
    old and new profile names, and no deploy occurred (the registry state is
    the only change)."""
    result = call(
        "PATCH",
        f"{BINDINGS}/4d8e2b1a-0000-4000-8000-000000000001",
        headers={"Idempotency-Key": "key-rebind"},
        json_body={"profileName": "fast"},
        content_type="application/merge-patch+json",
    )
    assert result.status == 200, result.body
    assert result.body["profileName"] == "fast"
    assert result.body["agent"] == "order-intake"

    audit = call("GET", f"{AUDIT}?targetType=agentModelBinding&action=binding.rebind")
    assert audit.status == 200
    assert audit.headers["x-total-count"] == "1"
    entry = audit.body[0]
    changed = {item["field"]: item for item in entry["changedFields"]}
    assert changed["profileName"]["oldValue"] == "reasoning"
    assert changed["profileName"]["newValue"] == "fast"


# --- 404: unknown references are reported, not guessed ----------------------


def test_unknown_profile_id_is_404_naming_it() -> None:
    result = call("GET", f"{PROFILES}/99999999-0000-4000-8000-000000000099")
    _assert_tmf_error(result, 404)
    assert "99999999-0000-4000-8000-000000000099" in result.body["message"]


def test_unknown_audit_entry_id_is_404_naming_it() -> None:
    result = call("GET", f"{AUDIT}/99999999-0000-4000-8000-000000000099")
    _assert_tmf_error(result, 404)
    assert "99999999-0000-4000-8000-000000000099" in result.body["message"]


# --- testModelProfile: the healthy probe shape ------------------------------


def test_test_profile_healthy_shape_and_no_side_effect() -> None:
    """Spec: 'Healthy profile passes the test' — the result reports healthy,
    names no credential value, and the profile record is unchanged."""
    before = call("GET", f"{PROFILES}/{FAST_ID}").body
    result = call("POST", f"{PROFILES}/{FAST_ID}/test")
    assert result.status == 200, result.body
    body = result.body
    assert body["@type"] == "ModelProfileTestResult"
    assert body["status"] == "healthy"
    assert body.get("reason") is None
    assert body["profile"]["id"] == str(FAST_ID)
    assert body["testedAt"]
    assert "SENTINEL" not in str(body), "no credential value anywhere"
    after = call("GET", f"{PROFILES}/{FAST_ID}").body
    assert after == before, "the profile record is unchanged"
    # Exactly one provider call, one attempt.
    assert len(probe_transport().calls) == 1


# --- audit trail shapes ------------------------------------------------------


def test_audit_list_newest_first_with_filters() -> None:
    """Spec: 'Profile changes are audited' — the trail is newest-first and
    filterable by targetType/targetId/action."""
    created = call(
        "POST",
        PROFILES,
        headers={"Idempotency-Key": "key-audit-create"},
        json_body={**VALID_CREATE, "name": "audit-target"},
    )
    assert created.status == 201
    listed = call("GET", AUDIT)
    assert listed.status == 200
    assert listed.headers["x-total-count"] == "2"
    # Newest first: the create entry precedes the seed entry.
    assert listed.body[0]["action"] == "profile.create"
    assert listed.body[0]["actor"] == "admin-contract-sub"
    assert listed.body[0]["actorKind"] == "user"
    assert listed.body[0]["targetType"] == "modelProfile"
    assert listed.body[0]["targetName"] == "audit-target"
    assert listed.body[0]["correlationId"]
    assert listed.body[0]["createdAt"]
    by_action = call("GET", f"{AUDIT}?action=profile.create")
    assert by_action.headers["x-total-count"] == "1"
    by_target = call("GET", f"{AUDIT}?targetType=modelProfile&targetId={created.body['id']}")
    assert by_target.headers["x-total-count"] == "1"


def test_audit_get_by_id() -> None:
    fetched = call(
        "GET", f"{AUDIT}/7a6b5c4d-0000-4000-8000-000000000001"
    )
    assert fetched.status == 200
    assert fetched.body["@type"] == "RegistryAuditEntry"
    assert fetched.body["action"] == "profile.update"


# --- reads are available to any authenticated caller ------------------------


def test_any_authenticated_caller_may_read_and_resolve() -> None:
    """Spec: 'Unauthenticated access is rejected' (the complement) — reads and
    resolution are available to authenticated callers; only mutations and the
    audit trail are admin-gated."""
    from model_registry_wsgi import CLIENT_CALLER, NONADMIN_CALLER

    for caller in (NONADMIN_CALLER, CLIENT_CALLER):
        set_caller(caller)
        listed = call("GET", PROFILES)
        assert listed.status == 200
        resolved = call("GET", f"{RESOLUTION}/reasoning")
        assert resolved.status == 200
        bindings_listed = call("GET", BINDINGS)
        assert bindings_listed.status == 200
    # The audit trail stays admin-only (scripted deny stands in for Cedar).
    set_policy(decision="EXPLICIT_DENY")
    audit = call("GET", AUDIT)
    _assert_tmf_error(audit, 403)


# --- events: the hub announcement legs --------------------------------------


def test_deactivate_announces_a_state_change_event() -> None:
    """Spec: 'Profile state change is announced' — deactivating publishes one
    ``ModelProfileStateChangeEvent`` naming the profile and its new state,
    with no ``orderid`` and no credential value."""
    result = call(
        "POST",
        f"{PROFILES}/{FAST_ID}/deactivate",
        headers={"Idempotency-Key": "key-deactivate"},
    )
    assert result.status == 200, result.body
    assert result.body["state"] == "inactive"
    envelopes = published_envelopes()
    assert len(envelopes) == 1
    envelope = envelopes[0]
    assert envelope["type"] == "galaxy.model-registry.ModelProfileStateChangeEvent"
    assert envelope["source"] == "urn:galaxy:model-registry"
    assert envelope["subject"] == str(FAST_ID)
    assert "orderid" not in envelope, "non-order events carry no orderid"
    data = envelope["data"]["event"]
    assert data["modelProfile"]["name"] == "fast"
    assert data["modelProfile"]["state"] == "inactive"
    assert data["modelProfile"]["changeType"] == "deactivated"
    assert data["modelProfile"]["actor"] == "admin-contract-sub"
    assert "SENTINEL" not in str(envelope), "no credential value"
    # The deactivated profile is no longer resolvable (the spec's
    # 'Deactivated profile is refused' leg).
    resolved = call("GET", f"{RESOLUTION}/fast")
    _assert_tmf_error(resolved, 409)
    assert resolved.body["reason"] == "ProfileDeactivated"


def test_rebind_announces_a_binding_change_event() -> None:
    """Spec: 'Rebinding is announced' — the rebind publishes one
    ``AgentModelBindingChangeEvent`` naming the agent, the old profile and the
    new profile."""
    result = call(
        "PATCH",
        f"{BINDINGS}/4d8e2b1a-0000-4000-8000-000000000001",
        headers={"Idempotency-Key": "key-rebind-event"},
        json_body={"profileName": "fast"},
        content_type="application/merge-patch+json",
    )
    assert result.status == 200
    envelopes = published_envelopes()
    assert len(envelopes) == 1
    envelope = envelopes[0]
    assert envelope["type"] == "galaxy.model-registry.AgentModelBindingChangeEvent"
    assert envelope["source"] == "urn:galaxy:model-registry"
    assert envelope["subject"] == "4d8e2b1a-0000-4000-8000-000000000001"
    assert "orderid" not in envelope
    data = envelope["data"]["event"]
    assert data["agentModelBinding"]["agent"] == "order-intake"
    assert data["agentModelBinding"]["previousProfileName"] == "reasoning"
    assert data["agentModelBinding"]["profileName"] == "fast"
    assert "SENTINEL" not in str(envelope), "no credential value"


# --- correlation id (m-0139 lesson) -----------------------------------------


def test_malformed_correlation_id_is_substituted_never_echoed() -> None:
    """The contract declares no ``maxLength`` on ``X-Correlation-Id`` — a
    malformed value is **substituted** with a fresh id, never echoed (the
    m-0139 lesson)."""
    hostile = "bad id with spaces and 'quotes'; DROP TABLE"
    result = call("GET", PROFILES, headers={"X-Correlation-Id": hostile})
    assert result.status == 200
    returned = result.headers.get("x-correlation-id", "")
    assert returned, "a correlation id is always returned"
    assert returned != hostile, "the malformed value is never echoed"
    assert "DROP TABLE" not in returned


def test_correlation_id_echoed_and_carried_into_audit() -> None:
    """T-11: the request's correlation id is echoed on the response and
    carried into the audit row of the mutation it triggered."""
    hostile_free = "corr-contract-42"
    created = call(
        "POST",
        PROFILES,
        headers={"Idempotency-Key": "key-corr", "X-Correlation-Id": hostile_free},
        json_body={**VALID_CREATE, "name": "corr-profile"},
    )
    assert created.status == 201
    assert created.headers.get("x-correlation-id") == hostile_free
    audit = call("GET", f"{AUDIT}?action=profile.create&targetId={created.body['id']}")
    assert audit.status == 200
    assert audit.body[0]["correlationId"] == hostile_free


# --- create: the happy path shape -------------------------------------------


def test_create_profile_returns_the_created_resource() -> None:
    """Spec: 'Profile is created and retrievable by name' — the created
    profile carries every submitted field and reads back by id."""
    payload = {**VALID_CREATE, "name": "created-profile", "fallbackProfileName": "fast"}
    created = call(
        "POST", PROFILES, headers={"Idempotency-Key": "key-create"}, json_body=payload
    )
    assert created.status == 201, created.body
    body = created.body
    assert body["@type"] == "ModelProfile"
    assert body["name"] == "created-profile"
    assert body["provider"] == "openai"
    assert body["baseUrl"] == "https://api.openai.com/v1"
    assert body["modelId"] == "gpt-4o"
    assert body["authType"] == "apiKey"
    assert body["timeoutSeconds"] == 60
    assert body["maxTokens"] == 4096
    assert body["fallbackProfileName"] == "fast"
    assert body["state"] == "active"
    assert body["createdAt"] and body["updatedAt"]
    fetched = call("GET", f"{PROFILES}/{body['id']}")
    assert fetched.status == 200
    assert fetched.body == body
    assert created.headers.get("location", "").endswith(body["id"])


def test_invalid_profile_is_400_naming_the_field() -> None:
    """Spec: 'Invalid profile is rejected' — a missing base URL, an unknown
    auth type, a non-positive timeout and a nonexistent fallback are each a
    400 naming the field; nothing is stored."""
    cases = [
        ({k: v for k, v in VALID_CREATE.items() if k != "baseUrl"}, "baseUrl"),
        ({**VALID_CREATE, "name": "bad-auth", "authType": "magic"}, "authType"),
        ({**VALID_CREATE, "name": "bad-timeout", "timeoutSeconds": 0}, "timeoutSeconds"),
        ({**VALID_CREATE, "name": "bad-fallback", "fallbackProfileName": "turbo"}, "turbo"),
    ]
    for index, (payload, needle) in enumerate(cases):
        result = call(
            "POST",
            PROFILES,
            headers={"Idempotency-Key": f"key-invalid-{index}"},
            json_body=payload,
        )
        _assert_tmf_error(result, 400)
        assert needle in result.body["message"], (
            f"the message names {needle}: {result.body['message']}"
        )
    listed = call("GET", PROFILES)
    assert listed.headers["x-total-count"] == "4", "no profile is stored"


def test_credential_value_submission_is_refused() -> None:
    """Spec: 'Credential value submission is refused' — a raw credential
    value in place of (or alongside) a secret reference fails validation; the
    value is not stored, echoed in the error, or logged."""
    sentinel = "sk-SENTINEL-CREDENTIAL-VALUE-DO-NOT-ECHO"
    for payload in (
        {**VALID_CREATE, "name": "cred-1", "secretReference": sentinel},
        {**VALID_CREATE, "name": "cred-2", "apiKey": sentinel},
    ):
        result = call(
            "POST",
            PROFILES,
            headers={"Idempotency-Key": "key-cred"},
            json_body=payload,
        )
        _assert_tmf_error(result, 400)
        assert sentinel not in str(result.body), "the value is never echoed"
    listed = call("GET", PROFILES)
    assert listed.headers["x-total-count"] == "4", "nothing is stored"