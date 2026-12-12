"""Unit tests for the orchestration deploy-time hub registration custom
resource (add-orchestration task 7.2; design › Integration Q6).

Proves, with fakes for the Secrets Manager client and the HTTP surface (no
AWS, no network):
- the THREE registrations (component=service-ordering / product-ordering /
  orchestration, all callback sqs:orchestration) are POSTed with the component
  M2M Bearer token and one fixed Idempotency-Key per registration;
- ensure-idempotent semantics per registration: 201 → success; 409
  AlreadyRegistered → success; any other status (incl. a 409 with another
  reason) → fail the deploy;
- the token exchange reads the secret at run time and never leaks it (a
  sentinel-secret caplog/exception test);
- the Registrations ResourceProperty overrides the defaults (and malformed
  values fail closed);
- Delete is a no-op (no HTTP, no secret read).
"""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest

import galaxy_orchestration_hub_registration.handler as handler_mod
from galaxy_orchestration_hub_registration.handler import lambda_handler

SECRET = "sentinel-m2m-client-secret-value"
TOKEN = "sentinel-access-token"


class FakeSecrets:
    """Minimal secretsmanager surface: one secret, the client secret."""

    def get_secret_value(self, SecretId: str) -> dict[str, str]:
        assert SecretId == "galaxy/dev/orchestration/m2m-client-secret"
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
    monkeypatch.setenv("GALAXY_M2M_CLIENT_ID", "orchestration-m2m-id-5678")
    monkeypatch.setenv(
        "GALAXY_AUTH_TOKEN_ENDPOINT",
        "https://users.example.com/oauth2/token",
    )
    monkeypatch.setenv(
        "GALAXY_M2M_SECRET_NAME", "galaxy/dev/orchestration/m2m-client-secret"
    )


def create_event(registrations: list[dict[str, str]] | None = None) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    if registrations is not None:
        properties["Registrations"] = json.dumps(registrations)
    return {
        "RequestType": "Create",
        "StackId": "stack-id",
        "RequestId": "request-id",
        "LogicalResourceId": "HubRegistration",
        "ResourceProperties": properties,
    }


def test_create_registers_all_three_with_token_and_idempotency_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http = HttpRecorder(
        [
            (200, json.dumps({"access_token": TOKEN})),
            (201, "{}"),
            (201, "{}"),
            (201, "{}"),
        ]
    )
    monkeypatch.setattr(handler_mod, "_get_secrets", lambda: FakeSecrets())
    monkeypatch.setattr(handler_mod, "_http_post", http)

    response = lambda_handler(create_event(), None)

    assert response["PhysicalResourceId"] == "hub-registration"
    assert response["Data"] == {
        "status": "registered",
        "outcomes": ["created", "created", "created"],
        "registrations": 3,
    }

    # First call: the client-credentials token exchange.
    token_url, token_headers, token_body = http.calls[0]
    assert token_url == "https://users.example.com/oauth2/token"
    assert token_headers["Content-Type"] == "application/x-www-form-urlencoded"
    assert f"client_secret={SECRET}" in token_body.decode()

    # The three registration POSTs (hub base + /tmf-api/event/v4/hub), all
    # callback sqs:orchestration, one fixed Idempotency-Key per registration.
    expected = [
        ("sqs:orchestration", "component=service-ordering"),
        ("sqs:orchestration", "component=product-ordering"),
        ("sqs:orchestration", "component=orchestration"),
    ]
    assert len(http.calls) == 4
    for index, (callback, query) in enumerate(expected):
        url, headers, body = http.calls[index + 1]
        assert url == "https://hub-api.example.com/tmf-api/event/v4/hub"
        assert headers["Authorization"] == f"Bearer {TOKEN}"
        assert (
            headers["Idempotency-Key"]
            == f"galaxy-orchestration-hub-registration-{index + 1}"
        )
        assert json.loads(body) == {"callback": callback, "query": query}


def test_409_already_registered_is_success_per_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http = HttpRecorder(
        [
            (200, json.dumps({"access_token": TOKEN})),
            (409, json.dumps({"reason": "AlreadyRegistered", "message": "active"})),
            (201, "{}"),
            (409, json.dumps({"reason": "AlreadyRegistered", "message": "active"})),
        ]
    )
    monkeypatch.setattr(handler_mod, "_get_secrets", lambda: FakeSecrets())
    monkeypatch.setattr(handler_mod, "_http_post", http)

    response = lambda_handler(create_event(), None)

    assert response["Data"]["outcomes"] == ["already", "created", "already"]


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
    http = HttpRecorder(
        [
            (200, json.dumps({"access_token": TOKEN})),
            (201, "{}"),
            (201, "{}"),
            (201, "{}"),
        ]
    )
    monkeypatch.setattr(handler_mod, "_get_secrets", lambda: FakeSecrets())
    monkeypatch.setattr(handler_mod, "_http_post", http)

    with caplog.at_level(logging.DEBUG):
        lambda_handler(create_event(), None)

    assert SECRET not in caplog.text
    assert TOKEN not in caplog.text


def test_registrations_property_overrides_the_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http = HttpRecorder(
        [
            (200, json.dumps({"access_token": TOKEN})),
            (201, "{}"),
        ]
    )
    monkeypatch.setattr(handler_mod, "_get_secrets", lambda: FakeSecrets())
    monkeypatch.setattr(handler_mod, "_http_post", http)

    response = lambda_handler(
        create_event(
            [{"callback": "sqs:orchestration", "query": "component=service-ordering"}]
        ),
        None,
    )

    assert response["Data"]["registrations"] == 1
    assert len(http.calls) == 2


def test_malformed_registrations_property_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http = HttpRecorder([])
    monkeypatch.setattr(handler_mod, "_get_secrets", lambda: FakeSecrets())
    monkeypatch.setattr(handler_mod, "_http_post", http)

    with pytest.raises(RuntimeError, match="callback \\+ query"):
        lambda_handler(create_event([{"callback": "sqs:orchestration"}]), None)


def test_delete_is_a_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    http = HttpRecorder([])
    monkeypatch.setattr(
        handler_mod,
        "_get_secrets",
        lambda: pytest.fail("Delete must not read the secret"),
    )
    monkeypatch.setattr(handler_mod, "_http_post", http)

    response = lambda_handler(
        {"RequestType": "Delete", "PhysicalResourceId": "hr"}, None
    )

    assert response["PhysicalResourceId"] == "hr"
    assert http.calls == []
