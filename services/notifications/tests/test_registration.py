"""Registration tests (task 6.4): register-idempotent (201/409 → done) and
the failure behavior (logged + metric'd, retried on the next deploy/rule
write, never corrupts state)."""

from __future__ import annotations

import json

import pytest

from notifications import registration


class _FakeHttp:
    """The hub HTTP seam: routes (method, url-fragment) → (status, body)."""

    def __init__(self, routes: dict[str, tuple[int, str]]):
        self.routes = routes
        self.calls: list[tuple[str, str, dict[str, str], bytes | None]] = []

    def request(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None = None
    ) -> tuple[int, str]:
        self.calls.append((method, url, headers, body))
        for fragment, response in self.routes.items():
            if fragment in url:
                return response
        return 404, "{}"


@pytest.fixture
def hub(monkeypatch: pytest.MonkeyPatch) -> _FakeHttp:
    monkeypatch.setenv("GALAXY_HUB_API_URL", "https://hub.example.internal")
    monkeypatch.setenv("GALAXY_M2M_CLIENT_ID", "client-notifications")
    monkeypatch.setenv(
        "GALAXY_AUTH_TOKEN_ENDPOINT", "https://auth.example.internal/token"
    )
    fake = _FakeHttp({})
    monkeypatch.setattr(registration, "_http_request", fake.request)
    # The M2M token: a fixed fake (the secret exchange is py-common's
    # delivered pattern, proven there).
    monkeypatch.setattr("notifications.m2m.m2m_token_provider", lambda: lambda: "token")
    return fake


def test_three_component_scoped_registrations() -> None:
    """The three component-scoped registrations (the hub query grammar is
    single-valued per key — L3)."""
    assert registration.REGISTRATIONS == (
        ("notifications-po", "component=product-ordering"),
        ("notifications-orch", "component=orchestration"),
        ("notifications-pm", "component=project-management"),
    )


def test_register_idempotent_201_and_409(hub: _FakeHttp) -> None:
    """201 → done; 409 AlreadyRegistered → done (a re-deploy or a CFN retry
    converges)."""
    hub.routes = {
        "/hub": (201, "{}"),  # first POST creates…
    }
    result = registration.lambda_handler({"RequestType": "Create"}, None)
    assert result["Data"]["status"] == "registered"
    assert result["Data"]["outcomes"] == ["created", "created", "created"]

    # A re-deploy: every registration already exists.
    hub.routes = {"/hub": (409, json.dumps({"reason": "AlreadyRegistered"}))}
    result2 = registration.lambda_handler({"RequestType": "Update"}, None)
    assert result2["Data"]["outcomes"] == ["already", "already", "already"]


def test_idempotency_key_is_deterministic_per_registration() -> None:
    """The content-derived key: same callback|query → same key (CFN retries
    converge); changed content registers fresh (the m-1253 lesson)."""
    key_a = registration._idempotency_key(
        "sqs:notifications-po", "component=product-ordering"
    )
    key_a2 = registration._idempotency_key(
        "sqs:notifications-po", "component=product-ordering"
    )
    key_b = registration._idempotency_key(
        "sqs:notifications-orch", "component=orchestration"
    )
    assert key_a == key_a2
    assert key_a != key_b


def test_registration_failure_fails_the_deploy(hub: _FakeHttp) -> None:
    """Any error other than 409 AlreadyRegistered fails the deploy
    (CloudFormation rolls back; the retry converges)."""
    hub.routes = {"/hub": (500, "{}")}
    with pytest.raises(RuntimeError):
        registration.lambda_handler({"RequestType": "Create"}, None)


def test_409_other_reason_fails_the_deploy(hub: _FakeHttp) -> None:
    hub.routes = {"/hub": (409, json.dumps({"reason": "SomethingElse"}))}
    with pytest.raises(RuntimeError):
        registration.lambda_handler({"RequestType": "Create"}, None)


def test_delete_is_a_noop() -> None:
    """The queues are owned by this stack (removed with it); the teardown
    runbook covers the registration cleanup."""
    result = registration.lambda_handler({"RequestType": "Delete"}, None)
    assert result["PhysicalResourceId"] == "notifications-hub-registration"
    assert "Data" not in result


def test_reconcile_presents_existing_registrations(hub: _FakeHttp) -> None:
    """The runtime reconcile (D3): a registration already active → present
    (no POST)."""
    hub.routes = {
        "/hub?state=active": (
            200,
            json.dumps(
                [
                    {"id": "sub-1", "consumerId": "notifications-po"},
                    {"id": "sub-2", "consumerId": "notifications-orch"},
                    {"id": "sub-3", "consumerId": "notifications-pm"},
                ]
            ),
        ),
    }
    outcomes = registration.reconcile_components_for_event_types(
        {
            "PlanJeopardyRaisedEvent",
            "ProductOrderCreateEvent",
            "MilestoneStateChangeEvent",
        }
    )
    assert outcomes == {
        "notifications-po": "present",
        "notifications-orch": "present",
        "notifications-pm": "present",
    }
    # No POST was made.
    assert not [call for call in hub.calls if call[0] == "POST"]


def test_reconcile_registers_a_missing_registration(hub: _FakeHttp) -> None:
    """A component referenced by an enabled rule but not yet registered →
    POST (201 → created)."""
    hub.routes = {
        "/hub?state=active": (200, json.dumps([])),  # nothing registered
        "/hub": (201, "{}"),
    }
    outcomes = registration.reconcile_components_for_event_types(
        {"PlanJeopardyRaisedEvent"}  # orchestration only
    )
    assert outcomes == {"notifications-orch": "created"}
    posts = [call for call in hub.calls if call[0] == "POST"]
    assert len(posts) == 1
    body = json.loads(posts[0][3].decode())  # type: ignore[union-attr]
    assert body == {
        "callback": "sqs:notifications-orch",
        "query": "component=orchestration",
    }


def test_reconcile_with_no_relevant_event_types_is_a_noop(hub: _FakeHttp) -> None:
    outcomes = registration.reconcile_components_for_event_types({"SomeOtherEvent"})
    assert outcomes == {}
    assert hub.calls == []
