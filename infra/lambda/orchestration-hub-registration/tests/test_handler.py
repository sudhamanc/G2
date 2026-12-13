"""Unit tests for the orchestration deploy-time hub registration custom
resource (add-orchestration task 7.2; design › Integration Q6 — the m-1253
decision m-1259).

Proves, with fakes for the Secrets Manager client and the HTTP surface (no
AWS, no network):
- the THREE registrations (component=service-ordering / product-ordering /
  orchestration) are POSTed with DISTINCT callbacks/consumer_ids
  (sqs:orchestration-so / -po / -self) and the component M2M Bearer token,
  one CONTENT-DERIVED Idempotency-Key per registration (a hash of
  callback|query — a fixed index key would replay the old registration's
  result when the content changes);
- ensure-idempotent semantics per registration: 201 → success; 409
  AlreadyRegistered → success; any other status (incl. a 409 with another
  reason) → fail the deploy;
- the legacy single-consumer cleanup (LegacyConsumerIds): the active
  subscription of each legacy consumer is listed and DELETEd (204 →
  unregistered; 404 → already-gone; none found → none); malformed property
  fails closed; without the property there are no legacy calls;
- the token exchange reads the secret at run time and never leaks it (a
  sentinel-secret caplog/exception test);
- the Registrations ResourceProperty overrides the defaults (and malformed
  values fail closed);
- Delete is a no-op (no HTTP, no secret read).
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

import pytest

import galaxy_orchestration_hub_registration.handler as handler_mod
from galaxy_orchestration_hub_registration.handler import lambda_handler

SECRET = "sentinel-m2m-client-secret-value"
TOKEN = "sentinel-access-token"


def expected_key(callback: str, query: str) -> str:
    """The content-derived idempotency key (mirrors the handler's derivation)."""
    digest = hashlib.sha256(f"{callback}|{query}".encode()).hexdigest()
    return f"galaxy-orchestration-hub-registration-{digest[:16]}"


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


def create_event(
    registrations: list[dict[str, str]] | None = None,
    legacy_consumer_ids: list[str] | None = None,
) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    if registrations is not None:
        properties["Registrations"] = json.dumps(registrations)
    if legacy_consumer_ids is not None:
        properties["LegacyConsumerIds"] = json.dumps(legacy_consumer_ids)
    return {
        "RequestType": "Create",
        "StackId": "stack-id",
        "RequestId": "request-id",
        "LogicalResourceId": "HubRegistration",
        "ResourceProperties": properties,
    }


def test_create_registers_all_three_with_distinct_consumers_and_content_keys(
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
        "legacyCleanup": {},
    }

    # First call: the client-credentials token exchange.
    token_url, token_headers, token_body = http.calls[0]
    assert token_url == "https://users.example.com/oauth2/token"
    assert token_headers["Content-Type"] == "application/x-www-form-urlencoded"
    assert f"client_secret={SECRET}" in token_body.decode()

    # The three registration POSTs (hub base + /tmf-api/event/v4/hub) with
    # DISTINCT callbacks/consumer_ids (the m-1253 decision) and one
    # content-derived Idempotency-Key per registration.
    expected = [
        ("sqs:orchestration-so", "component=service-ordering"),
        ("sqs:orchestration-po", "component=product-ordering"),
        ("sqs:orchestration-self", "component=orchestration"),
    ]
    assert len(http.calls) == 4
    for index, (callback, query) in enumerate(expected):
        url, headers, body = http.calls[index + 1]
        assert url == "https://hub-api.example.com/tmf-api/event/v4/hub"
        assert headers["Authorization"] == f"Bearer {TOKEN}"
        assert headers["Idempotency-Key"] == expected_key(callback, query)
        assert json.loads(body) == {"callback": callback, "query": query}
    # The three consumer_ids are distinct (the fix for the 409-swallowing).
    assert len({callback for callback, _ in expected}) == 3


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
            [
                {
                    "callback": "sqs:orchestration-so",
                    "query": "component=service-ordering",
                }
            ]
        ),
        None,
    )

    assert response["Data"]["registrations"] == 1
    assert len(http.calls) == 2


def test_legacy_consumer_is_listed_and_unregistered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The superseded single-consumer registration (board m-1253) is retired:
    the active subscription of the legacy consumer is found by list and
    DELETEd (the hub removes its bus rule — ADR-0014)."""
    calls: list[tuple[str, str]] = []

    def fake_request(
        method: str, url: str, headers: dict[str, str], body: bytes | None = None
    ) -> tuple[int, str]:
        calls.append((method, url))
        if method == "POST":
            if "oauth2/token" in url:
                return 200, json.dumps({"access_token": TOKEN})
            return 201, "{}"
        if method == "GET":
            assert "state=active" in url
            return 200, json.dumps(
                [
                    {
                        "id": "sub-legacy",
                        "consumerId": "orchestration",
                        "state": "active",
                    },
                    {
                        "id": "sub-other",
                        "consumerId": "orchestration-so",
                        "state": "active",
                    },
                ]
            )
        if method == "DELETE":
            assert url.endswith("/hub/sub-legacy")
            return 204, ""
        raise AssertionError(f"unexpected method {method}")

    monkeypatch.setattr(handler_mod, "_get_secrets", lambda: FakeSecrets())
    monkeypatch.setattr(handler_mod, "_http_request", fake_request)

    response = lambda_handler(create_event(legacy_consumer_ids=["orchestration"]), None)

    assert response["Data"]["legacyCleanup"] == {"orchestration": "unregistered"}
    # The legacy subscription is DELETEd; the NEW consumers' subscriptions are
    # never touched.
    assert (
        "DELETE",
        "https://hub-api.example.com/tmf-api/event/v4/hub/sub-legacy",
    ) in calls
    assert not any("sub-other" in url for _, url in calls)


def test_legacy_consumer_absent_is_a_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str]] = []

    def fake_request(
        method: str, url: str, headers: dict[str, str], body: bytes | None = None
    ) -> tuple[int, str]:
        calls.append((method, url))
        if method == "POST":
            if "oauth2/token" in url:
                return 200, json.dumps({"access_token": TOKEN})
            return 201, "{}"
        if method == "GET":
            # The legacy consumer is already retired (or never existed).
            return 200, json.dumps([])
        raise AssertionError(
            "DELETE must not run when no legacy subscription is active"
        )

    monkeypatch.setattr(handler_mod, "_get_secrets", lambda: FakeSecrets())
    monkeypatch.setattr(handler_mod, "_http_request", fake_request)

    response = lambda_handler(create_event(legacy_consumer_ids=["orchestration"]), None)

    assert response["Data"]["legacyCleanup"] == {"orchestration": "none"}


def test_legacy_unregister_404_is_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_request(
        method: str, url: str, headers: dict[str, str], body: bytes | None = None
    ) -> tuple[int, str]:
        if method == "POST":
            if "oauth2/token" in url:
                return 200, json.dumps({"access_token": TOKEN})
            return 201, "{}"
        if method == "GET":
            return 200, json.dumps(
                [{"id": "sub-legacy", "consumerId": "orchestration"}]
            )
        if method == "DELETE":
            # A concurrent retire won the race — 404 is success.
            return 404, json.dumps({"reason": "NotFound"})
        raise AssertionError(f"unexpected method {method}")

    monkeypatch.setattr(handler_mod, "_get_secrets", lambda: FakeSecrets())
    monkeypatch.setattr(handler_mod, "_http_request", fake_request)

    response = lambda_handler(create_event(legacy_consumer_ids=["orchestration"]), None)

    assert response["Data"]["legacyCleanup"] == {"orchestration": "already-gone"}


def test_legacy_unregister_error_fails_the_deploy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_request(
        method: str, url: str, headers: dict[str, str], body: bytes | None = None
    ) -> tuple[int, str]:
        if method == "POST":
            if "oauth2/token" in url:
                return 200, json.dumps({"access_token": TOKEN})
            return 201, "{}"
        if method == "GET":
            return 200, json.dumps(
                [{"id": "sub-legacy", "consumerId": "orchestration"}]
            )
        if method == "DELETE":
            return 500, "boom"
        raise AssertionError(f"unexpected method {method}")

    monkeypatch.setattr(handler_mod, "_get_secrets", lambda: FakeSecrets())
    monkeypatch.setattr(handler_mod, "_http_request", fake_request)

    with pytest.raises(RuntimeError, match="Hub registration failed"):
        lambda_handler(create_event(legacy_consumer_ids=["orchestration"]), None)


def test_malformed_legacy_consumer_ids_property_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http = HttpRecorder([])
    monkeypatch.setattr(handler_mod, "_get_secrets", lambda: FakeSecrets())
    monkeypatch.setattr(handler_mod, "_http_post", http)

    event = create_event()
    event["ResourceProperties"]["LegacyConsumerIds"] = '{"not": "an array"}'

    with pytest.raises(RuntimeError, match="JSON array of strings"):
        lambda_handler(event, None)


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
