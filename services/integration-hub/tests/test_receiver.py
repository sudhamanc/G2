"""Callback receiver tests (task 5.3, design §4.2; threat-model F-04/TM-IH-01/03).

The spec's six callback scenarios: "Valid callback resolves the waiting work
once", "Unsigned callback is rejected", "Stale signature outside the replay
window is rejected", "Unknown external reference is stored for audit",
"Callback payload failing the response mapping is rejected", "Callback for an
unregistered system is rejected" — plus the user-JWT rejection (TM-IH-03: no
JWT fallback path) and the off-host tokenUrl rejection (F-04).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any

import pytest
from galaxy_common import TmfApiError, TmfErrorKind

from integration_hub import receiver
from integration_hub.correlation import CorrelationStore
from tests.conftest import FakeDSQL, seed_caller, seed_system

SECRET = "callback-hmac-secret"
SECRET_ARN = "arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/integration-hub/registry/cosmos/callback-hmac-AbCdEf"


def _sign(
    body: str, *, timestamp: int | None = None, secret: str = SECRET
) -> dict[str, str]:
    ts = str(timestamp if timestamp is not None else int(time.time()))
    canonical = f"{ts}.{body}".encode()
    signature = hmac.new(secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()
    return {"X-Galaxy-Signature": signature, "X-Galaxy-Timestamp": ts}


@pytest.fixture
def db(hub_env: dict[str, Any]) -> FakeDSQL:
    hub_env["secrets"].secrets[SECRET_ARN] = SECRET
    seed_system(
        db=hub_env["db"],
        operations=[
            {
                "name": "activateService",
                "method": "POST",
                "path": "/services/activations",
                "completion": "callback",
                "responseMapping": "cosmos-resp",
                "externalRefPath": "$.activationId",
            }
        ],
        callback={
            "mode": "webhook",
            "verification": "hmac-sha256",
            "secretArn": SECRET_ARN,
        },
    )
    from tests.conftest import seed_mapping

    seed_mapping(
        hub_env["db"],
        mapping_id="cosmos-resp",
        direction="response",
        expression='{"state": state}',
    )
    seed_caller(hub_env["db"])
    hub_env["secrets"].secrets["galaxy/dev/inventory-sync/callback-hmac"] = (
        "recv-secret"
    )
    return hub_env["db"]


def _register_pending(
    db: FakeDSQL, hub_env: dict[str, Any], external_ref: str = "act-456"
) -> None:
    store = CorrelationStore(table=hub_env["corr"], ttl_days=7)
    store.register_pending(
        system_id="cosmos",
        external_ref=external_ref,
        caller="inventory-sync",
        mode="http",
        operation="activateService",
    )


def test_valid_callback_resolves_the_waiting_work_once(
    db: FakeDSQL, hub_env: dict[str, Any]
) -> None:
    """Spec: the first delivery resolves the wait; the duplicate is acked
    without side effects (exactly-once)."""
    _register_pending(db, hub_env)
    body = json.dumps({"activationId": "act-456", "state": "active"})
    headers = _sign(body)
    first = receiver.receive_callback(
        system_id="cosmos", headers=headers, raw_body=body
    )
    assert first.status == 200
    assert first.result == "completed"
    # The duplicate is a no-op.
    second = receiver.receive_callback(
        system_id="cosmos", headers=headers, raw_body=body
    )
    assert second.status == 200
    assert second.result == "duplicate"
    store = CorrelationStore(table=hub_env["corr"], ttl_days=7)
    row = store.get(system_id="cosmos", external_ref="act-456")
    assert row is not None and row["state"] == "completed"
    # The completion was routed to the caller (signed POST).
    assert hub_env["poster"].posts


def test_unsigned_callback_is_rejected(db: FakeDSQL, hub_env: dict[str, Any]) -> None:
    """Spec: no valid signature → rejected, not processed, no state change."""
    _register_pending(db, hub_env)
    body = json.dumps({"activationId": "act-456", "state": "active"})
    with pytest.raises(TmfApiError) as excinfo:
        receiver.receive_callback(system_id="cosmos", headers={}, raw_body=body)
    assert excinfo.value.kind == TmfErrorKind.AUTHENTICATION
    assert excinfo.value.reason == "InvalidSignature"
    store = CorrelationStore(table=hub_env["corr"], ttl_days=7)
    row = store.get(system_id="cosmos", external_ref="act-456")
    assert row is not None and row["state"] == "pending"  # not resolved


def test_tampered_signature_is_rejected(db: FakeDSQL, hub_env: dict[str, Any]) -> None:
    _register_pending(db, hub_env)
    body = json.dumps({"activationId": "act-456", "state": "active"})
    headers = _sign(body)
    headers["X-Galaxy-Signature"] = "0" * 64
    with pytest.raises(TmfApiError) as excinfo:
        receiver.receive_callback(system_id="cosmos", headers=headers, raw_body=body)
    assert excinfo.value.reason == "InvalidSignature"


def test_stale_signature_outside_the_replay_window_is_rejected(
    db: FakeDSQL, hub_env: dict[str, Any]
) -> None:
    """Spec: a timestamp older than 5 minutes → rejected; the wait is not
    resolved."""
    _register_pending(db, hub_env)
    body = json.dumps({"activationId": "act-456", "state": "active"})
    stale = int(time.time()) - receiver.REPLAY_WINDOW_S - 60
    headers = _sign(body, timestamp=stale)
    with pytest.raises(TmfApiError) as excinfo:
        receiver.receive_callback(system_id="cosmos", headers=headers, raw_body=body)
    assert excinfo.value.reason == "InvalidSignature"
    store = CorrelationStore(table=hub_env["corr"], ttl_days=7)
    row = store.get(system_id="cosmos", external_ref="act-456")
    assert row is not None and row["state"] == "pending"


def test_unknown_external_reference_is_stored_for_audit(
    db: FakeDSQL, hub_env: dict[str, Any]
) -> None:
    """Spec: a correctly signed callback for an unknown ref → 202, stored for
    audit, no wait resolved."""
    body = json.dumps({"activationId": "act-unknown", "state": "active"})
    headers = _sign(body)
    result = receiver.receive_callback(
        system_id="cosmos", headers=headers, raw_body=body
    )
    assert result.status == 202
    assert result.result == "stored-for-audit"
    store = CorrelationStore(table=hub_env["corr"], ttl_days=7)
    row = store.get(system_id="cosmos", external_ref="act-unknown")
    assert row is not None and row["state"] == "audit-only"


def test_payload_failing_the_response_mapping_is_rejected(
    db: FakeDSQL, hub_env: dict[str, Any]
) -> None:
    """Spec: a signed callback whose payload fails the response mapping → 4xx,
    the wait is not resolved."""
    _register_pending(db, hub_env)
    body = json.dumps({"activationId": "act-456", "state": "active"})
    headers = _sign(body)
    # Switch the active response mapping to one that fails against any data
    # (a JSONata type error) — the callback payload then fails validation.
    from integration_hub import mappings as mapping_service

    mapping_service.create_mapping_version(
        "cosmos-resp", {"expression": "1 + {}"}, actor="tester"
    )
    mapping_service.activate_mapping("cosmos-resp", version=2, actor="tester")
    with pytest.raises(TmfApiError) as excinfo:
        receiver.receive_callback(system_id="cosmos", headers=headers, raw_body=body)
    assert excinfo.value.reason == "InvalidCallbackPayload"
    store = CorrelationStore(table=hub_env["corr"], ttl_days=7)
    row = store.get(system_id="cosmos", external_ref="act-456")
    assert row is not None and row["state"] == "pending"  # not resolved


def test_callback_for_unregistered_system_is_rejected(
    db: FakeDSQL, hub_env: dict[str, Any]
) -> None:
    """Spec: an unregistered systemId → 404 TMF-shaped, not processed."""
    body = json.dumps({"activationId": "act-456", "state": "active"})
    headers = _sign(body)
    with pytest.raises(TmfApiError) as excinfo:
        receiver.receive_callback(system_id="telepathy", headers=headers, raw_body=body)
    assert excinfo.value.kind == TmfErrorKind.NOT_FOUND


def test_user_jwt_is_not_a_fallback_path(db: FakeDSQL, hub_env: dict[str, Any]) -> None:
    """TM-IH-03: a user JWT presented to the receiver is rejected — there is
    no JWT fallback path (the HMAC leg demands a valid signature)."""
    body = json.dumps({"activationId": "act-456", "state": "active"})
    headers = {
        "Authorization": "Bearer eyJhbGciOiJSUzI1NiJ9.user-jwt",
        "X-Galaxy-Signature": "0" * 64,
        "X-Galaxy-Timestamp": str(int(time.time())),
    }
    with pytest.raises(TmfApiError) as excinfo:
        receiver.receive_callback(system_id="cosmos", headers=headers, raw_body=body)
    assert excinfo.value.kind == TmfErrorKind.AUTHENTICATION


def test_off_host_token_url_is_rejected(hub_env: dict[str, Any]) -> None:
    """F-04: an oauth-bearer entry whose tokenUrl is off-host is rejected at
    the receiver (the endpoint is pinned to the registered host)."""
    from tests.conftest import seed_system as _seed

    hub_env["db"].tables["hub_system"].clear()
    _seed(
        hub_env["db"],
        system_id="oauth-sys",
        operations=[
            {
                "name": "activate",
                "method": "POST",
                "path": "/activate",
                "completion": "callback",
                "externalRefPath": "$.id",
            }
        ],
        callback={
            "mode": "webhook",
            "verification": "oauth-bearer",
            "tokenUrl": "https://evil.test/introspect",
        },
    )
    body = json.dumps({"id": "x"})
    headers = {"Authorization": "Bearer some-token"}
    with pytest.raises(TmfApiError) as excinfo:
        receiver.receive_callback(system_id="oauth-sys", headers=headers, raw_body=body)
    # The off-host endpoint is rejected (401 — the verification failed).
    assert excinfo.value.kind == TmfErrorKind.AUTHENTICATION
