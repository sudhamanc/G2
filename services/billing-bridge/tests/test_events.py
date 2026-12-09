"""Unit tests for events.py + m2m.py (task 5.1) — the envelope per event type
(subject/extensions/type), the two-row confirmation transaction,
publish-failure absorption, no event on any 400/409 path or within-``sent``
retry, and a sentinel-secret ``caplog`` test asserting the secret and token
appear in no log record."""

from __future__ import annotations

import json
import logging
from typing import Any, Self

import pytest
from galaxy_common.events import build_envelope
from galaxy_common.testing import make_api_event
from principals import SUBMITTER_M2M

from billing_bridge import events, m2m, router
from billing_bridge.hub_adapter import ConnectorResult

BASE = "/tmf-api/billingBridgeManagement/v5"
COLLECTION = f"{BASE}/billingInstruction"

_INSTRUCTION = {
    "id": "instr-1",
    "idempotency_key": "key-1",
    "kind": "charge-start",
    "state": "sent",
    "order_id": "po-77",
    "order_item_id": "oi-9",
    "product_specification_id": "spec-1",
    "billing_account_id": "ba-77",
    "charge_start_date": "2026-12-01",
    "system_id": "nrm-simulator",
    "external_charge_ref": "ch-x",
    "attempts": 1,
    "last_error": None,
    "confirmation_id": None,
    "created_at": "2026-12-01T09:00:00+00:00",
    "updated_at": "2026-12-01T09:00:01+00:00",
    "sent_at": "2026-12-01T09:00:01+00:00",
    "confirmed_at": None,
    "cancelled_at": None,
    "confirm_by": None,
}


# ==========================================================================
# Envelope per event type
# ==========================================================================


def test_instruction_state_change_envelope() -> None:
    spec = events.state_change_spec(instruction=_INSTRUCTION, state="sent")
    envelope = build_envelope(spec, correlation_id="corr-1")
    assert (
        envelope["type"] == "galaxy.billing-bridge.BillingInstructionStateChangeEvent"
    )
    assert envelope["source"] == "urn:galaxy:billing-bridge"
    assert envelope["subject"] == "instr-1"  # the instruction id
    assert envelope["orderid"] == "po-77"  # order-scoped
    assert envelope["correlationid"] == "corr-1"
    body = envelope["data"]["event"]["billingInstruction"]
    assert body["id"] == "instr-1"
    assert body["state"] == "sent"
    assert body["billingAccountId"] == "ba-77"
    # data.eventId == envelope id (consumers dedupe on it).
    assert envelope["data"]["eventId"] == envelope["id"]


def test_customer_bill_state_change_envelope() -> None:
    instruction_spec, bill_spec = events.confirmation_specs(
        instruction=_INSTRUCTION,
        state_entry_id="state-1",
        previous_state="pending",
        new_state="active",
        confirmed_at="2026-12-01T09:00:05+00:00",
        external_charge_ref="ch-x",
    )
    envelope = build_envelope(bill_spec, correlation_id="corr-1")
    assert envelope["type"] == "galaxy.billing-bridge.CustomerBillStateChangeEvent"
    assert envelope["source"] == "urn:galaxy:billing-bridge"
    assert envelope["subject"] == "oi-9"  # the order item id
    assert envelope["orderid"] == "po-77"
    body = envelope["data"]["event"]["customerBill"]
    assert body["id"] == "state-1"
    assert body["productOrderItem"] == "oi-9"
    assert body["billingAccount"] == "ba-77"
    assert body["state"] == "active"
    assert body["previousState"] == "pending"
    assert body["confirmedAt"] == "2026-12-01T09:00:05+00:00"
    assert body["externalChargeRef"] == "ch-x"
    # The instruction spec is the companion row.
    assert instruction_spec.event_type == "BillingInstructionStateChangeEvent"


# ==========================================================================
# Publish-failure absorption
# ==========================================================================


def test_publish_failure_is_absorbed(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    publisher: Any,
    seam: Any,
    registry: Any,
    catalog: Any,
    moto_table: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A publish failure never affects the response (the outbox sweeper
    recovers the row)."""
    from galaxy_common.events import HubPublishError

    publisher.raises = HubPublishError(500, "hub down")
    as_caller(SUBMITTER_M2M)
    result = router.handler(
        make_api_event(
            method="POST",
            path=COLLECTION,
            headers={"Idempotency-Key": "key-1"},
            body={
                "kind": "charge-start",
                "orderId": "po-77",
                "orderItemId": "oi-9",
                "productSpecification": {"id": "spec-billable"},
                "billingAccount": {"id": "ba-77"},
                "chargeStartDate": "2026-12-01",
            },
        ),
        None,
    )
    # The 201 is unaffected by the publish failure.
    assert result["statusCode"] == 201
    # The outbox row stays unpublished (the sweeper recovers it).
    rows = db_conn.tables.get("billing_bridge_outbox", [])
    assert rows
    assert all(row.get("published_at") is None for row in rows)


# ==========================================================================
# No event on 400/409 paths or within-sent retries
# ==========================================================================


def test_no_event_on_rejected_payload(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    publisher: Any,
    seam: Any,
    registry: Any,
    catalog: Any,
    moto_table: Any,
) -> None:
    as_caller(SUBMITTER_M2M)
    result = router.handler(
        make_api_event(
            method="POST",
            path=COLLECTION,
            headers={"Idempotency-Key": "key-1"},
            body={"kind": "charge-start", "orderId": "po-77"},  # missing fields
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert publisher.published == []


def test_no_event_on_non_billable(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    publisher: Any,
    seam: Any,
    registry: Any,
    catalog: Any,
    moto_table: Any,
) -> None:
    as_caller(SUBMITTER_M2M)
    result = router.handler(
        make_api_event(
            method="POST",
            path=COLLECTION,
            headers={"Idempotency-Key": "key-1"},
            body={
                "kind": "charge-start",
                "orderId": "po-77",
                "orderItemId": "oi-11",
                "productSpecification": {"id": "spec-not-billable"},
                "billingAccount": {"id": "ba-77"},
                "chargeStartDate": "2026-12-01",
            },
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert publisher.published == []  # not-billable publishes nothing


def test_within_sent_retry_emits_no_event(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    publisher: Any,
    seam: Any,
    registry: Any,
    catalog: Any,
    moto_table: Any,
) -> None:
    """A re-dispatch of a ``sent`` instruction (the sweeper's retry) extends
    the deadline but emits no event (the state does not change)."""
    seam.invoke_result = ConnectorResult(
        status="accepted", external_ref="ch-x", data=None, error=None
    )
    as_caller(SUBMITTER_M2M)
    created = router.handler(
        make_api_event(
            method="POST",
            path=COLLECTION,
            headers={"Idempotency-Key": "key-1"},
            body={
                "kind": "charge-start",
                "orderId": "po-77",
                "orderItemId": "oi-9",
                "productSpecification": {"id": "spec-billable"},
                "billingAccount": {"id": "ba-77"},
                "chargeStartDate": "2026-12-01",
            },
        ),
        None,
    )
    assert created["statusCode"] == 201
    published_after_accept = len(publisher.published)  # accepted + sent

    # A second dispatch of the same instruction (the sweeper's re-dispatch).
    from galaxy_common import db as galaxy_db

    from billing_bridge import accept, repository

    def work(conn: Any) -> dict[str, Any] | None:
        return repository.load_instruction_by_idempotency_key(conn, "key-1")

    instruction = galaxy_db.transaction(work, provider=provider)
    assert instruction is not None
    result = seam.invoke(
        system_id="nrm-simulator",
        operation="startCharge",
        payload={},
        idempotency_key="key-1",
        correlation_id="corr-sweep",
    )
    accept.apply_dispatch_result(instruction, result, correlation_id="corr-sweep")
    # No new event (the state stayed sent).
    assert len(publisher.published) == published_after_accept


# ==========================================================================
# Sentinel-secret caplog test (threat-model 6)
# ==========================================================================


def test_m2m_secret_and_token_never_appear_in_logs(
    secrets: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The M2M client secret and the exchanged token appear in no log record
    (the sentinel values are unique strings the log must not contain)."""
    import urllib.request

    monkeypatch.setenv("GALAXY_M2M_CLIENT_ID", "client-test")
    monkeypatch.setenv("GALAXY_AUTH_TOKEN_ENDPOINT", "https://token.example.com/token")
    sentinel_secret = "SENTINEL-m2m-client-secret-DO-NOT-LOG"
    sentinel_token = "SENTINEL-access-token-DO-NOT-LOG"
    secrets.secrets["galaxy/dev/billing-bridge/m2m-client-secret"] = sentinel_secret

    class FakeResponse:
        status = 200

        def read(self) -> bytes:
            return json.dumps({"access_token": sentinel_token}).encode()

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            pass

    def fake_urlopen(request: Any, timeout: Any = None) -> FakeResponse:
        return FakeResponse()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    m2m.reset_token_cache()
    with caplog.at_level(logging.DEBUG):
        token = m2m.m2m_token_provider()()
    assert token == sentinel_token
    logged = caplog.text
    assert sentinel_secret not in logged
    assert sentinel_token not in logged
    m2m.reset_token_cache()


def test_m2m_token_is_cached(secrets: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The token is cached 55 min per warm environment (the secret is read
    once)."""
    import urllib.request

    monkeypatch.setenv("GALAXY_M2M_CLIENT_ID", "client-test")
    monkeypatch.setenv("GALAXY_AUTH_TOKEN_ENDPOINT", "https://token.example.com/token")
    secrets.secrets["galaxy/dev/billing-bridge/m2m-client-secret"] = "test-secret"
    calls = {"n": 0}

    class FakeResponse:
        status = 200

        def read(self) -> bytes:
            calls["n"] += 1
            return json.dumps({"access_token": f"token-{calls['n']}"}).encode()

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            pass

    monkeypatch.setattr(
        urllib.request, "urlopen", lambda request, timeout=None: FakeResponse()
    )
    m2m.reset_token_cache()
    provider = m2m.m2m_token_provider()
    first = provider()
    second = provider()
    assert first == second == "token-1"
    assert calls["n"] == 1  # the cached token — no second exchange
    m2m.reset_token_cache()
