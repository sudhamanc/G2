"""Local end-to-end: the hub invokes the stub target and the signed callback
completes the wait (task 6.1 verify; design D15/§10).

The stub target (``services/integration-hub-stub``) stands in for a vendor
fulfillment system: the hub invokes it (202 + external ref), registers the
correlation, and the stub's signed callback — delivered to a fake receiver —
completes the wait exactly once; a replay is a no-op duplicate.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from integration_hub_stub.handler import StubState, make_handler

from integration_hub import invoke, receiver, transports
from integration_hub.correlation import CorrelationStore
from tests.conftest import seed_caller, seed_mapping, seed_system


class _RecordingPoster:
    def __init__(self) -> None:
        self.calls: list[tuple[str, bytes, dict[str, str]]] = []

    def __call__(self, url: str, body: bytes, headers: dict[str, str]) -> int:
        self.calls.append((url, body, headers))
        return 200


def _stub_event(
    method: str, path: str, headers: dict[str, str] | None = None
) -> dict[str, Any]:
    return {
        "requestContext": {"http": {"method": method, "path": path}},
        "headers": {k.lower(): v for k, v in (headers or {}).items()},
        "body": None,
    }


def test_end_to_end_invoke_callback_completes(
    hub_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    db = hub_env["db"]
    secret_arn = (
        "arn:aws:secretsmanager:us-east-2:123456789012:secret:"
        "galaxy/dev/integration-hub/registry/stub/callback-hmac-AbCdEf"
    )
    hub_env["secrets"].secrets[secret_arn] = "stub-callback-secret"
    hub_env["secrets"].secrets["galaxy/dev/inventory-sync/callback-hmac"] = (
        "recv-secret"
    )
    seed_system(
        db,
        system_id="stub",
        base_url="https://stub.test",
        operations=[
            {
                "name": "activateService",
                "method": "POST",
                "path": "/services/activations",
                "completion": "callback",
                "responseMapping": "stub-resp",
                "externalRefPath": "$.activationId",
            }
        ],
        callback={
            "mode": "webhook",
            "verification": "hmac-sha256",
            "secretArn": secret_arn,
        },
    )
    seed_mapping(
        db,
        mapping_id="stub-resp",
        system_id="stub",
        direction="response",
        expression='{"state": state}',
    )
    seed_caller(db)

    # The stub target: its callback poster records the signed payload (the
    # test delivers it to the hub receiver afterwards — the normal order).
    monkeypatch.setenv("GALAXY_HUB_CALLBACK_URL", "https://hub.test/callbacks/stub")
    monkeypatch.setenv("GALAXY_STUB_CALLBACK_SECRET", "stub-callback-secret")
    poster = _RecordingPoster()
    stub_handler = make_handler(
        state=StubState(), poster=poster, sleep=lambda _s: None, sync_callback=True
    )

    # The hub's transport calls the stub in-process.
    class _StubTransport:
        name = "rest"

        def execute(
            self, req: transports.TransportRequest
        ) -> transports.TransportOutcome:
            response = stub_handler(
                _stub_event(
                    "POST",
                    "/services/activations",
                    {"Idempotency-Key": req.idempotency_key},
                ),
                None,
            )
            body = json.loads(response["body"])
            if response["statusCode"] != 202:
                from integration_hub.domain import classify_http_status

                classified = classify_http_status(response["statusCode"])
                return transports.TransportOutcome(
                    status="failed", error=classified.error
                )
            return transports.TransportOutcome(
                status="completed", http_status=202, body=body
            )

    monkeypatch.setattr(transports, "RestTransport", lambda **kw: _StubTransport())

    caller = invoke.CallerRow(
        component="inventory-sync",
        client_id="caller-client-1",
        mode="http",
        callback_url="https://inventory-sync.test/callbacks/inventory-sync",
        receiver_secret_arn="galaxy/dev/inventory-sync/callback-hmac",
        function_arn=None,
    )
    request = invoke.InvokeRequestModel.model_validate(
        {
            "systemId": "stub",
            "operation": "activateService",
            "payload": {"productType": "dia"},
            "idempotencyKey": "e2e-1",
            "correlationId": "corr-e2e",
        }
    )
    result = invoke.run_invoke(request=request, caller=caller)
    assert result.status == "accepted"
    external_ref = result.external_ref
    assert external_ref

    # The correlation is registered (pending) before the callback arrives.
    store = CorrelationStore(table=hub_env["corr"], ttl_days=7)
    row = store.get(system_id="stub", external_ref=external_ref)
    assert row is not None and row["state"] == "pending"

    # Deliver the stub's signed callback to the hub receiver (normal order).
    assert len(poster.calls) == 1
    _url, raw, headers = poster.calls[0]
    outcome = receiver.receive_callback(
        system_id="stub", headers=headers, raw_body=raw.decode("utf-8")
    )
    assert outcome.status == 200
    assert outcome.result == "completed"

    # The wait is completed exactly once.
    final = store.get(system_id="stub", external_ref=external_ref)
    assert final is not None and final["state"] == "completed"

    # A replayed callback is a no-op duplicate.
    replay = receiver.receive_callback(
        system_id="stub", headers=headers, raw_body=raw.decode("utf-8")
    )
    assert replay.result == "duplicate"
