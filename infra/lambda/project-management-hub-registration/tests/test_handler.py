"""Unit tests for the project-management deploy-time hub registration custom
resource (add-project-management-core task 7.2; design › §6).

Proves, with fakes for the Secrets Manager client and the HTTP surface (no
AWS, no network):
- the registration POST carries the design's callback/query, the component M2M
  Bearer token and the fixed Idempotency-Key;
- ensure-idempotent semantics: 201 → success; 409 AlreadyRegistered → success;
  any other status (incl. a 409 with another reason) → fail the deploy;
- the token exchange reads the secret at run time and never leaks it (a
  sentinel-secret caplog/exception test);
- Delete is a no-op (no HTTP, no secret read).
"""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest

import galaxy_project_management_hub_registration.handler as handler_mod
from galaxy_project_management_hub_registration.handler import lambda_handler

SECRET = "sentinel-m2m-client-secret-value"
TOKEN = "sentinel-access-token"


class FakeSecrets:
    """Minimal secretsmanager surface: one secret, the client secret."""

    def get_secret_value(self, SecretId: str) -> dict[str, str]:
        assert SecretId == "galaxy/dev/project-management/m2m-client-secret"
        return {"SecretString": SECRET}


class HttpRecorder:
    """Records every _http_post call and replays queued (status, body) pairs."""

    def __init__(self, responses: list[tuple[int, str]]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, dict[str, str], bytes]] = []

    def __call__(
        self, url: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, str]:
        self.calls.append((url, headers, body))
        if not self.responses:
            raise AssertionError("unexpected HTTP call")
        return self.responses.pop(0)


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GALAXY_HUB_API_URL", "https://hub-api.example.com")
    monkeypatch.setenv("GALAXY_M2M_CLIENT_ID", "project-management-m2m-id-1234")
    monkeypatch.setenv(
        "GALAXY_AUTH_TOKEN_ENDPOINT",
        "https://users.example.com/oauth2/token",
    )
    monkeypatch.setenv(
        "GALAXY_M2M_SECRET_NAME", "galaxy/dev/project-management/m2m-client-secret"
    )


def create_event() -> dict[str, Any]:
    return {
        "RequestType": "Create",
        "StackId": "stack-id",
        "RequestId": "request-id",
        "LogicalResourceId": "HubRegistration",
        "ResourceProperties": {
            "Callback": "sqs:project-management",
            "Query": "component=product-ordering",
        },
    }


def test_create_registers_with_token_and_idempotency_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http = HttpRecorder([(200, json.dumps({"access_token": TOKEN})), (201, "{}")])
    monkeypatch.setattr(handler_mod, "_get_secrets", lambda: FakeSecrets())
    monkeypatch.setattr(handler_mod, "_http_post", http)

    response = lambda_handler(create_event(), None)

    assert response["PhysicalResourceId"] == "hub-registration"
    assert response["Data"] == {"status": "registered", "outcome": "created"}

    # First call: the client-credentials token exchange.
    token_url, token_headers, token_body = http.calls[0]
    assert token_url == "https://users.example.com/oauth2/token"
    assert token_headers["Content-Type"] == "application/x-www-form-urlencoded"
    assert f"client_secret={SECRET}" in token_body.decode()

    # Second call: the registration POST (hub base + /tmf-api/event/v4/hub).
    url, headers, body = http.calls[1]
    assert url == "https://hub-api.example.com/tmf-api/event/v4/hub"
    assert headers["Authorization"] == f"Bearer {TOKEN}"
    assert headers["Idempotency-Key"] == "galaxy-project-management-hub-registration"
    assert json.loads(body) == {
        "callback": "sqs:project-management",
        "query": "component=product-ordering",
    }


def test_flowback_registration_uses_a_per_callback_idempotency_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # add-appointment-flowback task 8.4: the SECOND registration CR instance
    # (same function + provider) registers the flowback channel. The hub's
    # idempotency gateway keys stored results by handler + principal + key
    # hash — both registrations share the handler and the M2M principal, so
    # the flowback registration MUST carry a different Idempotency-Key or the
    # gateway replays the first registration's stored result.
    http = HttpRecorder([(200, json.dumps({"access_token": TOKEN})), (201, "{}")])
    monkeypatch.setattr(handler_mod, "_get_secrets", lambda: FakeSecrets())
    monkeypatch.setattr(handler_mod, "_http_post", http)

    event = {
        "RequestType": "Create",
        "StackId": "stack-id",
        "RequestId": "request-id",
        "LogicalResourceId": "HubRegistrationFlowback",
        "ResourceProperties": {
            "Callback": "sqs:project-management-flowback",
            "Query": "component=integration-hub",
        },
    }
    response = lambda_handler(event, None)

    assert response["Data"] == {"status": "registered", "outcome": "created"}
    url, headers, body = http.calls[1]
    assert url == "https://hub-api.example.com/tmf-api/event/v4/hub"
    assert headers["Idempotency-Key"] == (
        "galaxy-project-management-hub-registration#sqs:project-management-flowback"
    )
    assert json.loads(body) == {
        "callback": "sqs:project-management-flowback",
        "query": "component=integration-hub",
    }


def test_default_registration_key_is_unchanged_by_the_flowback_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The delivered first registration keeps its fixed key bit-for-bit (no
    # behavior change on re-deploy); the two keys must differ.
    assert handler_mod._idempotency_key("sqs:project-management") == (
        "galaxy-project-management-hub-registration"
    )
    assert handler_mod._idempotency_key("sqs:project-management-flowback") != (
        handler_mod._idempotency_key("sqs:project-management")
    )


def test_409_already_registered_is_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http = HttpRecorder(
        [
            (200, json.dumps({"access_token": TOKEN})),
            (409, json.dumps({"reason": "AlreadyRegistered", "message": "active"})),
        ]
    )
    monkeypatch.setattr(handler_mod, "_get_secrets", lambda: FakeSecrets())
    monkeypatch.setattr(handler_mod, "_http_post", http)

    response = lambda_handler(create_event(), None)

    assert response["Data"] == {"status": "registered", "outcome": "already"}


def test_409_other_reason_fails_the_deploy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http = HttpRecorder(
        [
            (200, json.dumps({"access_token": TOKEN})),
            (409, json.dumps({"reason": "SomethingElse"})),
        ]
    )
    monkeypatch.setattr(handler_mod, "_get_secrets", lambda: FakeSecrets())
    monkeypatch.setattr(handler_mod, "_http_post", http)

    with pytest.raises(RuntimeError, match="Hub registration failed"):
        lambda_handler(create_event(), None)


def test_other_error_status_fails_the_deploy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http = HttpRecorder(
        [
            (200, json.dumps({"access_token": TOKEN})),
            (403, json.dumps({"reason": "Forbidden"})),
        ]
    )
    monkeypatch.setattr(handler_mod, "_get_secrets", lambda: FakeSecrets())
    monkeypatch.setattr(handler_mod, "_http_post", http)

    with pytest.raises(RuntimeError, match="Hub registration failed"):
        lambda_handler(create_event(), None)


def test_token_exchange_failure_fails_without_secret_detail(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    http = HttpRecorder([(400, json.dumps({"error": "invalid_client"}))])
    monkeypatch.setattr(handler_mod, "_get_secrets", lambda: FakeSecrets())
    monkeypatch.setattr(handler_mod, "_http_post", http)

    with (
        caplog.at_level(logging.DEBUG),
        pytest.raises(RuntimeError, match="Hub registration failed") as excinfo,
    ):
        lambda_handler(create_event(), None)

    # The secret and the token appear in NO log record and NO exception message.
    assert SECRET not in caplog.text
    assert SECRET not in str(excinfo.value)
    assert TOKEN not in str(excinfo.value)


def test_secret_never_appears_in_logs_on_success(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    http = HttpRecorder([(200, json.dumps({"access_token": TOKEN})), (201, "{}")])
    monkeypatch.setattr(handler_mod, "_get_secrets", lambda: FakeSecrets())
    monkeypatch.setattr(handler_mod, "_http_post", http)

    with caplog.at_level(logging.DEBUG):
        lambda_handler(create_event(), None)

    assert SECRET not in caplog.text
    assert TOKEN not in caplog.text


def test_delete_is_a_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    http = HttpRecorder([])
    monkeypatch.setattr(
        handler_mod,
        "_get_secrets",
        lambda: pytest.fail("Delete must not read the secret"),
    )
    monkeypatch.setattr(handler_mod, "_http_post", http)

    response = lambda_handler(
        {
            "RequestType": "Delete",
            "PhysicalResourceId": "hub-registration",
            "ResourceProperties": {},
        },
        None,
    )

    assert response["PhysicalResourceId"] == "hub-registration"
    assert http.calls == []
