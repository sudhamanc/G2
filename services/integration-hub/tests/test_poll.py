"""Poll pipeline tests (task 5.5, design §4.6).

The spec scenario "Polling operation completes from polled status" (a stub
reports ``pending`` then ``completed``, no callback required), poll-from-store
(no target call), the non-destructive pending leg and the seam-semantics
unknown-system leg.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import pytest

from integration_hub import poll, ssrf, transports
from integration_hub.correlation import CorrelationStore
from integration_hub.domain import ErrorCode
from tests.conftest import FakeDSQL, seed_system

CALLER = "caller-client-1"


class ScriptedHttpClient:
    """Returns queued canned responses in order (no network)."""

    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self.responses = responses
        self.calls = 0

    def request(self, method: str, url: str, **kwargs: Any) -> ssrf.HttpResponse:
        body = self.responses[min(self.calls, len(self.responses) - 1)]
        self.calls += 1
        return ssrf.HttpResponse(
            status=200, headers={}, body=json.dumps(body).encode("utf-8")
        )


@pytest.fixture
def db(hub_env: dict[str, Any]) -> FakeDSQL:
    seed_system(
        hub_env["db"],
        operations=[
            {
                "name": "activateService",
                "method": "POST",
                "path": "/services/activations",
                "completion": "poll",
                "externalRefPath": "$.activationId",
                "status": {"path": "/services/activations/{id}"},
            }
        ],
    )
    return hub_env["db"]


def _poll_request(**overrides: Any) -> poll.PollRequestModel:
    payload: dict[str, Any] = {
        "systemId": "cosmos",
        "operation": "activateService",
        "externalRef": "act-456",
        "correlationId": "corr-10",
    }
    payload.update(overrides)
    return poll.PollRequestModel.model_validate(payload)


def test_polling_completes_from_polled_status(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec: the stub reports pending then completed; the hub polls until the
    work finishes — no callback required."""
    store = CorrelationStore(table=hub_env["corr"], ttl_days=7)
    store.register_pending(
        system_id="cosmos",
        external_ref="act-456",
        caller="inventory-sync",
        mode="http",
        operation="activateService",
    )
    # First poll: pending. Second poll: completed.
    client = ScriptedHttpClient(
        [{"state": "pending"}, {"state": "completed", "data": {"x": 1}}]
    )
    monkeypatch.setattr(transports, "RestTransport", lambda **kw: _Wrap(client))
    first = poll.run_poll(_poll_request())
    assert first.status == "pending"
    second = poll.run_poll(_poll_request())
    assert second.status == "confirmed"
    # Without a status.responseMapping the raw response body is the data.
    assert second.data == {"state": "completed", "data": {"x": 1}}
    assert second.confirmed_at
    # The completion is recorded (delivered=true — the sweeper skips it).
    row = store.get(system_id="cosmos", external_ref="act-456")
    assert row is not None and row["state"] == "completed"
    assert row["delivered"] is True


class _Wrap:
    def __init__(self, client: ScriptedHttpClient) -> None:
        self._client = client
        self.name = "rest"

    def execute(self, req: transports.TransportRequest) -> transports.TransportOutcome:
        response = self._client.request(req.method, req.url)
        return transports.TransportOutcome(
            status="completed", http_status=200, body=json.loads(response.body)
        )


def test_poll_from_store_makes_no_target_call(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A completion already in the store → confirmed with **no** target call."""
    store = CorrelationStore(table=hub_env["corr"], ttl_days=7)
    store.register_pending(
        system_id="cosmos",
        external_ref="act-456",
        caller="inventory-sync",
        mode="http",
        operation="activateService",
    )
    store.complete(
        system_id="cosmos", external_ref="act-456", result={"data": {"state": "active"}}
    )
    client = ScriptedHttpClient([{"state": "completed"}])
    monkeypatch.setattr(transports, "RestTransport", lambda **kw: _Wrap(client))
    result = poll.run_poll(_poll_request())
    assert result.status == "confirmed"
    assert result.data == {"state": "active"}
    assert client.calls == 0  # no target call


def test_target_fault_during_poll_is_pending_not_failed(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Non-destructive: a target fault during poll is ``pending`` (the caller's
    next poll retries), never ``failed``."""
    store = CorrelationStore(table=hub_env["corr"], ttl_days=7)
    store.register_pending(
        system_id="cosmos",
        external_ref="act-456",
        caller="inventory-sync",
        mode="http",
        operation="activateService",
    )

    class _Faulty:
        name = "rest"

        def execute(
            self, req: transports.TransportRequest
        ) -> transports.TransportOutcome:
            from integration_hub.domain import ConnectorError

            return transports.TransportOutcome(
                status="failed",
                error=ConnectorError(
                    retryable=True, code="connection-error", message="down"
                ),
            )

    monkeypatch.setattr(transports, "RestTransport", lambda **kw: _Faulty())
    result = poll.run_poll(_poll_request())
    assert result.status == "pending"
    # The row is untouched (still pending).
    row = store.get(system_id="cosmos", external_ref="act-456")
    assert row is not None and row["state"] == "pending"


def test_unknown_system_is_a_seam_business_outcome(db: FakeDSQL) -> None:
    result = poll.run_poll(_poll_request(systemId="telepathy"))
    assert result.status == "failed"
    assert result.error is not None
    assert result.error.code == ErrorCode.UNKNOWN_SYSTEM.value
    assert result.error.retryable is False


def test_unknown_operation_is_a_seam_business_outcome(db: FakeDSQL) -> None:
    result = poll.run_poll(_poll_request(operation="nope"))
    assert result.error is not None
    assert result.error.code == ErrorCode.UNKNOWN_OPERATION.value


def test_status_mapping_via_response_mapping(
    db: FakeDSQL, hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a ``status.responseMapping``, the mapped ``{state, data}`` governs."""
    from tests.conftest import seed_mapping

    seed_system(
        hub_env["db"],
        operations=[
            {
                "name": "activateService",
                "method": "POST",
                "path": "/services/activations",
                "completion": "poll",
                "externalRefPath": "$.activationId",
                "status": {
                    "path": "/services/activations/{id}",
                    "responseMapping": "cosmos-status",
                },
            }
        ],
    )
    seed_mapping(
        hub_env["db"],
        mapping_id="cosmos-status",
        direction="response",
        expression='{"state": $.finished ? "completed" : "pending", "data": $}',
    )
    store = CorrelationStore(table=hub_env["corr"], ttl_days=7)
    store.register_pending(
        system_id="cosmos",
        external_ref="act-456",
        caller="inventory-sync",
        mode="http",
        operation="activateService",
    )
    client = ScriptedHttpClient([{"finished": True, "result": "done"}])
    monkeypatch.setattr(transports, "RestTransport", lambda **kw: _Wrap(client))
    result = poll.run_poll(_poll_request())
    assert result.status == "confirmed"


def test_poll_step2a_echoes_stored_result_data_json_safely(
    db: FakeDSQL, hub_env: dict[str, Any]
) -> None:
    """BB-DEV-5 (test-report §10.16): a completed correlation's stored
    ``result.data`` reads back from DynamoDB with **Decimal** numbers (boto3's
    default deserializer); step 2a must return JSON-serializable data
    (int/float), not Decimal — pre-fix the handler's ``json.dumps`` raised
    ``TypeError`` and ``/poll`` answered 500, so the sweeper's poll fallback
    poisoned itself (the first poll that completed the correlation broke
    every later poll)."""
    store = CorrelationStore(table=hub_env["corr"], ttl_days=7)
    store.register_pending(
        system_id="cosmos",
        external_ref="act-456",
        caller="inventory-sync",
        mode="http",
        operation="activateService",
    )
    store.complete(
        system_id="cosmos",
        external_ref="act-456",
        result={"data": {"amount": 19.99, "count": 3}},
    )
    # The hazard is real at the DynamoDB level: the raw stored item carries
    # Decimal numbers (the test table is a real moto DynamoDB table).
    raw = hub_env["corr"].get_item(Key={"pk": "cosmos#act-456"})["Item"]
    assert isinstance(raw["result"]["data"]["count"], Decimal)
    assert isinstance(raw["result"]["data"]["amount"], Decimal)

    # Step 2a: the store holds the result — confirmed, no target call.
    result = poll.run_poll(_poll_request())
    assert result.status == "confirmed"
    assert result.data == {"amount": 19.99, "count": 3}
    assert not isinstance(result.data["count"], Decimal)
    assert not isinstance(result.data["amount"], Decimal)
    # The seam envelope serializes cleanly (pre-fix: TypeError → /poll 500).
    body = json.loads(json.dumps(result.to_envelope()))
    assert body["status"] == "confirmed"
    assert body["data"]["amount"] == 19.99
    assert body["data"]["count"] == 3
