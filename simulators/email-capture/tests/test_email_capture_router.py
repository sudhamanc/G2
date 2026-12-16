"""Email-capture simulator tests (task 7.1): the constant-time comparison
path, 401 on missing/wrong key on every capture op, control-API auth,
mid-run scenario switching and reset determinism."""

from __future__ import annotations

import json
from typing import Any

import pytest
from galaxy_common.auth import Caller
from galaxy_common.testing import make_api_event

from email_capture_simulator import deps, router
from email_capture_simulator.store import get_store, reset_store

API_KEY = "the-capture-api-key"


class _FakeSecrets:
    def __init__(self, value: str = API_KEY):
        self.value = value
        self.calls: list[str] = []

    def get_secret_value(self, *, SecretId: str) -> dict[str, str]:
        self.calls.append(SecretId)
        return {"SecretString": self.value}


@pytest.fixture(autouse=True)
def _stage(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The API-key secret fake + a fresh store + a clean key cache; the
    control API's authenticate is restored after every test."""
    monkeypatch.setenv("GALAXY_AUTH_ISSUER", "https://auth.example.internal")
    monkeypatch.setenv("GALAXY_AUTH_AUDIENCE", "client-test")
    deps.set_secrets(_FakeSecrets())
    router.reset_api_key_cache()
    reset_store()
    import galaxy_common.handler as handler_mod

    original = handler_mod.authenticate
    yield
    handler_mod.authenticate = original
    deps.reset()
    router.reset_api_key_cache()
    reset_store()


def _stage_admin(monkeypatch: pytest.MonkeyPatch, *, admin: bool = True) -> None:
    """Stage a verified caller on the control API's authenticate (the
    factory's auth seam)."""
    import galaxy_common.handler as handler_mod
    from galaxy_common import auth as auth_module

    roles = ("admin",) if admin else ("customerProjectManager",)

    def fake_authenticate(event: Any, config: Any) -> Caller:
        caller = Caller(kind="user", subject="user-test", roles=roles)
        auth_module._current_caller.set(caller)
        return caller

    monkeypatch.setattr(handler_mod, "authenticate", fake_authenticate)


def _capture_event(
    method: str,
    path: str,
    *,
    body: Any = None,
    key: str | None = API_KEY,
    query: str = "",
) -> dict[str, Any]:
    headers = {"X-Api-Key": key} if key is not None else {}
    return make_api_event(
        method=method, path=path, headers=headers, body=body, query_string=query
    )


def _control_event(method: str, path: str, *, body: Any = None) -> dict[str, Any]:
    return make_api_event(
        method=method, path=path, headers={"Idempotency-Key": "cfg-key"}, body=body
    )


# --------------------------------------------------------------------------
# The capture API — API-key auth (TM-1/V-7)
# --------------------------------------------------------------------------


def test_capture_post_records_one_message_verbatim() -> None:
    response = router.handler(
        _capture_event(
            "POST",
            "/v1/emails",
            body={
                "to": "pm-1@example.internal",
                "from": "galaxy-notifications@example.internal",
                "subject": "Jeopardy on order po-1",
                "body": "Order po-1: a plan item is in jeopardy.",
                "correlationId": "corr-abc-123",
            },
        ),
        None,
    )
    assert response["statusCode"] == 201
    receipt = json.loads(response["body"])
    assert receipt["id"]
    assert receipt["receivedAt"]
    emails, total = get_store().list_emails()
    assert total == 1
    recorded = emails[0]
    # Recorded verbatim (the inbox is an exact record of what arrived).
    assert recorded["to"] == "pm-1@example.internal"
    assert recorded["subject"] == "Jeopardy on order po-1"
    assert recorded["body"] == "Order po-1: a plan item is in jeopardy."
    assert recorded["correlationId"] == "corr-abc-123"


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "/v1/emails", {"to": "a@b.c", "subject": "s", "body": "b"}),
        ("GET", "/v1/emails", None),
        ("GET", "/v1/emails/some-id", None),
    ],
)
def test_missing_key_is_401_on_every_capture_op(
    method: str, path: str, body: Any
) -> None:
    """TM-1/V-7: a missing key is a vendor-style 401 on ALL THREE capture
    ops."""
    response = router.handler(_capture_event(method, path, body=body, key=None), None)
    assert response["statusCode"] == 401
    error = json.loads(response["body"])
    assert error["code"] == "401"
    assert error["reason"]  # non-empty


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "/v1/emails", {"to": "a@b.c", "subject": "s", "body": "b"}),
        ("GET", "/v1/emails", None),
        ("GET", "/v1/emails/some-id", None),
    ],
)
def test_wrong_key_is_401_on_every_capture_op(
    method: str, path: str, body: Any
) -> None:
    response = router.handler(
        _capture_event(method, path, body=body, key="wrong-key"), None
    )
    assert response["statusCode"] == 401


def test_constant_time_comparison_path() -> None:
    """V-7: the comparison is ``hmac.compare_digest`` (constant time) — the
    source is pinned (never an early-exit ``==``)."""
    import inspect

    source = inspect.getsource(router._require_api_key)
    assert "hmac.compare_digest" in source
    # No plain equality comparison of the key.
    assert "expected ==" not in source
    assert "== expected" not in source


def test_api_key_is_never_echoed_in_responses() -> None:
    """V-7: the key value never appears in any response body."""
    response = router.handler(
        _capture_event(
            "POST",
            "/v1/emails",
            body={"to": "a@b.c", "subject": "s", "body": "b"},
        ),
        None,
    )
    assert API_KEY not in response["body"]
    assert API_KEY not in json.dumps(response["headers"])


def test_unknown_attribute_is_a_vendor_400() -> None:
    """The closed capture payload: an unknown attribute is a vendor-style
    400; nothing is recorded."""
    response = router.handler(
        _capture_event(
            "POST",
            "/v1/emails",
            body={"to": "a@b.c", "subject": "s", "body": "b", "cc": "x@y.z"},
        ),
        None,
    )
    assert response["statusCode"] == 400
    error = json.loads(response["body"])
    assert "cc" in (error.get("message") or "")
    _emails, total = get_store().list_emails()
    assert total == 0


def test_missing_required_field_is_a_vendor_400() -> None:
    response = router.handler(
        _capture_event("POST", "/v1/emails", body={"to": "a@b.c", "subject": "s"}),
        None,
    )
    assert response["statusCode"] == 400


def test_list_filters_and_paging_headers() -> None:
    for index in range(3):
        router.handler(
            _capture_event(
                "POST",
                "/v1/emails",
                body={
                    "to": "pm-1@example.internal"
                    if index < 2
                    else "pm-2@example.internal",
                    "subject": f"Subject {index}",
                    "body": "b",
                },
            ),
            None,
        )
    response = router.handler(_capture_event("GET", "/v1/emails"), None)
    assert response["statusCode"] == 200
    assert response["headers"]["x-total-count"] == "3"
    assert response["headers"]["x-result-count"] == "3"
    # Newest first.
    body = json.loads(response["body"])
    assert body[0]["subject"] == "Subject 2"

    filtered = router.handler(
        _capture_event("GET", "/v1/emails", query="to=pm-1@example.internal"), None
    )
    assert json.loads(filtered["headers"]["x-total-count"]) == 2
    assert len(json.loads(filtered["body"])) == 2

    contains = router.handler(
        _capture_event("GET", "/v1/emails", query="subjectContains=Subject%201"), None
    )
    assert len(json.loads(contains["body"])) == 1

    paged = router.handler(
        _capture_event("GET", "/v1/emails", query="offset=1&limit=1"), None
    )
    assert len(json.loads(paged["body"])) == 1


def test_retrieve_by_id_and_404() -> None:
    created = router.handler(
        _capture_event(
            "POST", "/v1/emails", body={"to": "a@b.c", "subject": "s", "body": "b"}
        ),
        None,
    )
    email_id = json.loads(created["body"])["id"]
    found = router.handler(_capture_event("GET", f"/v1/emails/{email_id}"), None)
    assert found["statusCode"] == 200
    missing = router.handler(_capture_event("GET", "/v1/emails/nope"), None)
    assert missing["statusCode"] == 404


# --------------------------------------------------------------------------
# Scenario control (mid-run switchable) + reset determinism
# --------------------------------------------------------------------------


def test_reject_all_scenario_rejects_and_records_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bounded-retries demo leg: ``reject-all`` rejects every capture
    with a vendor-style 503 and records NOTHING."""
    _stage_admin(monkeypatch)
    router.handler(
        _control_event("POST", "/_sim/email/config", body={"scenario": "reject-all"}),
        None,
    )
    response = router.handler(
        _capture_event(
            "POST", "/v1/emails", body={"to": "a@b.c", "subject": "s", "body": "b"}
        ),
        None,
    )
    assert response["statusCode"] == 503
    error = json.loads(response["body"])
    assert "reject-all" in (error.get("reason") or error.get("message") or "")
    _emails, total = get_store().list_emails()
    assert total == 0  # records nothing


def test_mid_run_scenario_switching(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mid-run switchable, no redeployment: reject-all → happy → the next
    capture records."""
    _stage_admin(monkeypatch)
    router.handler(
        _control_event("POST", "/_sim/email/config", body={"scenario": "reject-all"}),
        None,
    )
    rejected = router.handler(
        _capture_event(
            "POST", "/v1/emails", body={"to": "a@b.c", "subject": "s", "body": "b"}
        ),
        None,
    )
    assert rejected["statusCode"] == 503
    # Flip to happy mid-run.
    router.handler(
        _control_event("POST", "/_sim/email/config", body={"scenario": "happy"}),
        None,
    )
    accepted = router.handler(
        _capture_event(
            "POST", "/v1/emails", body={"to": "a@b.c", "subject": "s", "body": "b"}
        ),
        None,
    )
    assert accepted["statusCode"] == 201
    _emails, total = get_store().list_emails()
    assert total == 1  # only the happy capture recorded


def test_reset_determinism(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reset: empty inbox + default config (the deterministic seed before
    every test)."""
    _stage_admin(monkeypatch)
    router.handler(
        _capture_event(
            "POST", "/v1/emails", body={"to": "a@b.c", "subject": "s", "body": "b"}
        ),
        None,
    )
    router.handler(
        _control_event("POST", "/_sim/email/config", body={"scenario": "reject-all"}),
        None,
    )
    response = router.handler(_control_event("POST", "/_sim/email/reset"), None)
    assert response["statusCode"] == 200
    assert json.loads(response["body"]) == {
        "status": "reset",
        "defaultScenario": "happy",
    }
    _emails, total = get_store().list_emails()
    assert total == 0
    config = get_store().get_config()
    assert config == {"scenario": "happy", "latencyMs": 0}


def test_invalid_config_is_a_400_and_the_previous_config_remains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Invalid configuration is a TMF-shaped 400 and the PREVIOUS
    configuration remains in effect."""
    _stage_admin(monkeypatch)
    router.handler(
        _control_event("POST", "/_sim/email/config", body={"scenario": "happy"}),
        None,
    )
    bad = router.handler(
        _control_event("POST", "/_sim/email/config", body={"scenario": "explode"}),
        None,
    )
    assert bad["statusCode"] == 400
    # The previous config remains.
    config = get_store().get_config()
    assert config["scenario"] == "happy"

    bad_latency = router.handler(
        _control_event("POST", "/_sim/email/config", body={"latencyMs": -5}),
        None,
    )
    assert bad_latency["statusCode"] == 400


def test_control_api_requires_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    """The control API is admin-protected (Cognito JWT + the delivered
    admin role, handler-side, fail closed)."""
    _stage_admin(monkeypatch, admin=False)
    response = router.handler(_control_event("GET", "/_sim/email/config"), None)
    assert response["statusCode"] == 403
    assert json.loads(response["body"])["reason"] == "Forbidden"


def test_control_config_requires_idempotency_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The control commands carry the Idempotency-Key convention (§8.2)."""
    _stage_admin(monkeypatch)
    event = make_api_event(
        method="POST", path="/_sim/email/config", body={"scenario": "happy"}
    )
    response = router.handler(event, None)
    assert response["statusCode"] == 400
    assert json.loads(response["body"])["reason"] == "MissingIdempotencyKey"


def test_get_config_returns_the_current_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stage_admin(monkeypatch)
    router.handler(
        _control_event("POST", "/_sim/email/config", body={"latencyMs": 250}), None
    )
    response = router.handler(_control_event("GET", "/_sim/email/config"), None)
    assert response["statusCode"] == 200
    assert json.loads(response["body"]) == {"scenario": "happy", "latencyMs": 250}


def test_unknown_route_is_a_vendor_404() -> None:
    response = router.handler(
        make_api_event(method="GET", path="/v1/nope", headers={"X-Api-Key": API_KEY}),
        None,
    )
    assert response["statusCode"] == 404
    assert json.loads(response["body"])["reason"] == "not found"


def test_api_key_secret_is_read_at_run_time() -> None:
    """The key lives only in Secrets Manager — read at run time (the secret
    id is the delivered name; the value never hard-coded)."""
    secrets = _FakeSecrets()
    deps.set_secrets(secrets)
    router.reset_api_key_cache()
    router.handler(
        _capture_event(
            "POST", "/v1/emails", body={"to": "a@b.c", "subject": "s", "body": "b"}
        ),
        None,
    )
    assert secrets.calls == [router.API_KEY_SECRET_NAME]
    assert router.API_KEY_SECRET_NAME == "galaxy/dev/email-capture-simulator/api-key"
