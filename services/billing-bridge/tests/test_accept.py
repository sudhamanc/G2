"""Unit tests for the shared accept handler (task 4.3) — the spec scenarios:

- "Sync submission creates the instruction" (201 ``accepted``, retrievable);
- "Async submission with the same key returns the original result"
  (unique-violation → original result, no second instruction or event);
- "Invalid payload is rejected" (400 naming the field);
- "Non-billable items are skipped" (``not-billable``, no instruction);
- "No registered billing system rejects the instruction" (400, nothing stored);
- each inline-dispatch outcome;
- the submitted ``billingAccountId`` is stored byte-for-byte (m-0778).
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from galaxy_common.testing import make_api_event
from principals import SUBMITTER_M2M

from billing_bridge import accept, router
from billing_bridge.hub_adapter import (
    ConnectorError,
    ConnectorResult,
    RegistryUnavailableError,
)

BASE = "/tmf-api/billingBridgeManagement/v5"
COLLECTION = f"{BASE}/billingInstruction"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _charge_start_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "@type": "BillingInstruction",
        "kind": "charge-start",
        "orderId": "po-77",
        "orderItemId": "oi-9",
        "productSpecification": {
            "id": "spec-billable",
            "@type": "ProductSpecificationRef",
        },
        "billingAccount": {"id": "ba-77", "@type": "BillingAccountRef"},
        "chargeStartDate": "2026-12-01",
    }
    body.update(overrides)
    return body


def _create(event_body: dict[str, Any], *, key: str = "key-1") -> dict[str, Any]:
    return make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": key},
        body=event_body,
    )


# ==========================================================================
# Sync submission creates the instruction
# ==========================================================================


def test_sync_submission_creates_the_instruction(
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
    result = router.handler(_create(_charge_start_body()), None)
    assert result["statusCode"] == 201
    body = _body(result)
    assert body["id"] and body["href"] and body["@type"] == "BillingInstruction"
    assert body["state"] == "accepted"
    assert body["kind"] == "charge-start"
    assert result["headers"]["location"] == body["href"]
    # The instruction is retrievable by id.
    get = make_api_event(method="GET", path=f"{COLLECTION}/{body['id']}")
    as_caller(SUBMITTER_M2M)
    fetched = router.handler(get, None)
    assert fetched["statusCode"] == 200
    assert _body(fetched)["id"] == body["id"]
    # Exactly one instruction was stored.
    assert len(db_conn.tables.get("billing_instruction", [])) == 1


def test_m0778_billing_account_id_recorded_verbatim(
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
    """m-0778: the submitted ``billingAccountId`` is recorded byte-for-byte —
    never invented, normalized or mutated."""
    as_caller(SUBMITTER_M2M)
    submitted = "  Ba-77/MixedCase-ünicode  "
    result = router.handler(
        _create(_charge_start_body(billingAccount={"id": submitted})), None
    )
    assert result["statusCode"] == 201
    rows = db_conn.tables["billing_instruction"]
    assert rows[0]["billing_account_id"] == submitted
    states = db_conn.tables["billing_state"]
    assert states[0]["billing_account_id"] == submitted
    # And the resource surfaces it verbatim.
    assert _body(result)["billingAccount"]["id"] == submitted


# ==========================================================================
# Invalid payload is rejected
# ==========================================================================


@pytest.mark.parametrize(
    ("overrides", "named_field"),
    [
        ({"billingAccount": None}, "billingAccount"),
        ({"chargeStartDate": None}, "chargeStartDate"),
        ({"productSpecification": None}, "productSpecification"),
    ],
)
def test_invalid_payload_is_rejected_naming_the_field(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    publisher: Any,
    seam: Any,
    registry: Any,
    catalog: Any,
    moto_table: Any,
    overrides: dict[str, Any],
    named_field: str,
) -> None:
    as_caller(SUBMITTER_M2M)
    result = router.handler(_create(_charge_start_body(**overrides)), None)
    assert result["statusCode"] == 400
    body = _body(result)
    assert body["code"] == "400"
    assert named_field in body["message"]
    assert "billing_instruction" not in db_conn.tables  # nothing stored


def test_closed_payload_rejects_unknown_key(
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
    result = router.handler(_create(_charge_start_body(state="confirmed")), None)
    assert result["statusCode"] == 400
    assert "state" in _body(result)["message"]


def test_external_charge_ref_rejected_on_charge_start(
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
    result = router.handler(_create(_charge_start_body(externalChargeRef="ch-x")), None)
    assert result["statusCode"] == 400
    assert "externalChargeRef" in _body(result)["message"]


# ==========================================================================
# No registered billing system rejects the instruction
# ==========================================================================


def test_no_billing_system_rejects_with_400_and_nothing_stored(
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
    registry.entries = []
    as_caller(SUBMITTER_M2M)
    result = router.handler(_create(_charge_start_body()), None)
    assert result["statusCode"] == 400
    body = _body(result)
    assert body["reason"] == "BillingSystemNotRegistered"
    assert "billing_instruction" not in db_conn.tables
    assert "billing_state" not in db_conn.tables


def test_ambiguous_billing_system_rejects_with_400(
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
    registry.entries = [{"id": "nrm-simulator"}, {"id": "other-billing"}]
    as_caller(SUBMITTER_M2M)
    result = router.handler(_create(_charge_start_body()), None)
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "AmbiguousBillingSystem"
    assert "billing_instruction" not in db_conn.tables


def test_hub_unreachable_with_no_cache_is_503(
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
    registry.raises = RegistryUnavailableError("hub down")
    as_caller(SUBMITTER_M2M)
    result = router.handler(_create(_charge_start_body()), None)
    assert result["statusCode"] == 503
    assert "billing_instruction" not in db_conn.tables


def test_unresolvable_product_specification_is_400(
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
        _create(_charge_start_body(productSpecification={"id": "spec-unknown"})),
        None,
    )
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "UnresolvableProductSpecification"
    assert "billing_instruction" not in db_conn.tables


# ==========================================================================
# Non-billable items are skipped
# ==========================================================================


def test_non_billable_items_are_skipped(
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
        _create(_charge_start_body(productSpecification={"id": "spec-not-billable"})),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["@type"] == "BillingState"
    assert body["state"] == "not-billable"
    # No instruction created; no event published.
    assert "billing_instruction" not in db_conn.tables
    assert publisher.published == []
    states = db_conn.tables["billing_state"]
    assert states[0]["state"] == "not-billable"


# ==========================================================================
# Async submission with the same key returns the original result
# ==========================================================================


def test_async_duplicate_key_returns_the_original_result(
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
    # Sync create first.
    as_caller(SUBMITTER_M2M)
    created = router.handler(_create(_charge_start_body()), None)
    assert created["statusCode"] == 201
    original_id = _body(created)["id"]
    published_after_create = len(publisher.published)

    # The async entry with the SAME key (a different principal — the queue
    # path has no caller): the UNIQUE(idempotency_key) guard resolves to the
    # original instruction; no second instruction, no second event.
    result = accept.accept_async(
        _charge_start_body(), idempotency_key="key-1", correlation_id="corr-async"
    )
    assert result.outcome == "duplicate-key"
    assert result.response.status == 201
    assert result.response.body["id"] == original_id
    assert len(db_conn.tables["billing_instruction"]) == 1
    assert len(publisher.published) == published_after_create


# ==========================================================================
# Inline dispatch outcomes
# ==========================================================================


def test_inline_dispatch_accepted_transitions_to_sent(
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
    seam.invoke_result = ConnectorResult(
        status="accepted", external_ref="ch-abc123", data=None, error=None
    )
    as_caller(SUBMITTER_M2M)
    result = router.handler(_create(_charge_start_body()), None)
    assert result["statusCode"] == 201  # the 201 still reports accepted
    assert _body(result)["state"] == "accepted"
    # The inline dispatch moved the instruction to sent (the PONR moment).
    row = db_conn.tables["billing_instruction"][0]
    assert row["state"] == "sent"
    assert row["external_charge_ref"] == "ch-abc123"
    assert row["system_id"] == "nrm-simulator"
    # The dispatch carried the instruction's OWN idempotency key.
    assert seam.invocations[0]["idempotency_key"] == "key-1"
    # Two events: accepted + sent.
    types = [env["type"] for env in publisher.published]
    assert types == [
        "galaxy.billing-bridge.BillingInstructionStateChangeEvent",
        "galaxy.billing-bridge.BillingInstructionStateChangeEvent",
    ]


def test_inline_dispatch_completed_confirms_in_one_path(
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
    """The sync charge stop: completed → the dispatch is recorded (PONR) and
    the guarded confirmation applies — billing state ``stopped``."""
    seam.invoke_result = ConnectorResult(
        status="completed",
        external_ref="ch-abc123",
        data={"chargeId": "ch-abc123", "status": "stopped"},
        error=None,
    )
    # Seed an active billing state so the charge-stop resolves.
    from billing_bridge import repository

    def work(conn: Any) -> None:
        repository.upsert_state_pending(
            conn,
            order_id="po-77",
            order_item_id="oi-9",
            billing_account_id="ba-77",
            in_flight_instruction_id="seed",
            in_flight_instruction_kind="charge-start",
            transitioned_at=__import__("datetime").datetime.now(
                __import__("datetime").UTC
            ),
        )
        repository.confirm_state(
            conn,
            order_id="po-77",
            order_item_id="oi-9",
            state="active",
            transitioned_at=__import__("datetime").datetime.now(
                __import__("datetime").UTC
            ),
            external_charge_ref="ch-abc123",
        )

    from galaxy_common import db as galaxy_db

    galaxy_db.transaction(work, provider=provider)

    as_caller(SUBMITTER_M2M)
    body = {
        "kind": "charge-stop",
        "orderId": "po-77",
        "orderItemId": "oi-9",
    }
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 201
    # CR-BB-01: the stop without a submitted billingAccount resolves the
    # recorded account — the 201 resource carries it (never an empty id).
    assert _body(result)["billingAccount"]["id"] == "ba-77"
    row = db_conn.tables["billing_instruction"][0]
    assert row["state"] == "confirmed"  # sent recorded, then confirmed
    assert row["external_charge_ref"] == "ch-abc123"
    assert row["billing_account_id"] == "ba-77"
    state_row = db_conn.tables["billing_state"][0]
    assert state_row["state"] == "stopped"
    # Two events on confirmation: instruction confirmed + customer bill.
    types = [env["type"] for env in publisher.published]
    assert "galaxy.billing-bridge.CustomerBillStateChangeEvent" in types


def test_inline_dispatch_failed_retries_within_policy(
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
    seam.invoke_result = ConnectorResult(
        status="failed",
        external_ref=None,
        data=None,
        error=ConnectorError(
            retryable=True, code="target-timeout", message="read timeout"
        ),
    )
    as_caller(SUBMITTER_M2M)
    result = router.handler(_create(_charge_start_body()), None)
    assert result["statusCode"] == 201
    row = db_conn.tables["billing_instruction"][0]
    # A retryable failure: the instruction stays accepted with the bumped
    # attempt count (attempts < max — no state change, no event).
    assert row["state"] == "accepted"
    assert row["attempts"] == 1
    assert row["last_error"] == "target-timeout: read timeout"
    # Only the accepted event (the retry emits nothing).
    assert len(publisher.published) == 1


def test_inline_dispatch_failed_exhausted_marks_failed_with_fallout(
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
    monkeypatch.setenv("GALAXY_BILLING_MAX_ATTEMPTS", "1")
    seam.invoke_result = ConnectorResult(
        status="failed",
        external_ref=None,
        data=None,
        error=ConnectorError(
            retryable=False, code="target-4xx", message="charge start rejected"
        ),
    )
    as_caller(SUBMITTER_M2M)
    result = router.handler(_create(_charge_start_body()), None)
    assert result["statusCode"] == 201
    row = db_conn.tables["billing_instruction"][0]
    assert row["state"] == "failed"
    # The billing state became failed (charge-start failure).
    state_row = db_conn.tables["billing_state"][0]
    assert state_row["state"] == "failed"
    # A fallout item names the order item, the instruction and the reason.
    fallout_rows = db_conn.tables["billing_fallout"]
    assert len(fallout_rows) == 1
    assert fallout_rows[0]["order_item_id"] == "oi-9"
    assert fallout_rows[0]["instruction_id"] == row["id"]
    assert "charge start rejected" in fallout_rows[0]["reason"]
    # The failed event carries the reason.
    failed_event = publisher.published[-1]
    assert failed_event["data"]["event"]["billingInstruction"]["state"] == "failed"
    assert failed_event["data"]["event"]["billingInstruction"]["lastError"]


# ==========================================================================
# Charge-stop resolution
# ==========================================================================


def test_charge_stop_without_active_charge_is_409(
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
        _create({"kind": "charge-stop", "orderId": "po-77", "orderItemId": "oi-9"}),
        None,
    )
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "StateConflict"
    assert "billing_instruction" not in db_conn.tables


def test_charge_stop_ref_disagreement_is_409(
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
    from datetime import UTC, datetime

    from billing_bridge import repository

    def work(conn: Any) -> None:
        repository.upsert_state_pending(
            conn,
            order_id="po-77",
            order_item_id="oi-9",
            billing_account_id="ba-77",
            in_flight_instruction_id="seed",
            in_flight_instruction_kind="charge-start",
            transitioned_at=datetime.now(UTC),
        )
        repository.confirm_state(
            conn,
            order_id="po-77",
            order_item_id="oi-9",
            state="active",
            transitioned_at=datetime.now(UTC),
            external_charge_ref="ch-recorded",
        )

    from galaxy_common import db as galaxy_db

    galaxy_db.transaction(work, provider=provider)
    as_caller(SUBMITTER_M2M)
    result = router.handler(
        _create(
            {
                "kind": "charge-stop",
                "orderId": "po-77",
                "orderItemId": "oi-9",
                "externalChargeRef": "ch-other",
            }
        ),
        None,
    )
    assert result["statusCode"] == 409
    assert "billing_instruction" not in db_conn.tables


# ==========================================================================
# Charge-stop billing-account resolution (CR-BB-01)
# ==========================================================================


def _seed_active_charge(
    provider: Any, *, billing_account_id: str = "ba-77", ref: str = "ch-recorded"
) -> None:
    """Seed an ``active`` billing state for po-77/oi-9 (the preconditions a
    charge-stop resolves against)."""
    from datetime import UTC, datetime

    from galaxy_common import db as galaxy_db

    from billing_bridge import repository

    def work(conn: Any) -> None:
        repository.upsert_state_pending(
            conn,
            order_id="po-77",
            order_item_id="oi-9",
            billing_account_id=billing_account_id,
            in_flight_instruction_id="seed",
            in_flight_instruction_kind="charge-start",
            transitioned_at=datetime.now(UTC),
        )
        repository.confirm_state(
            conn,
            order_id="po-77",
            order_item_id="oi-9",
            state="active",
            transitioned_at=datetime.now(UTC),
            external_charge_ref=ref,
        )

    galaxy_db.transaction(work, provider=provider)


def test_charge_stop_with_matching_billing_account_is_201(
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
    """A submitted billingAccount agreeing with the recorded one is recorded
    verbatim (m-0778) — the 201 resource carries it."""
    _seed_active_charge(provider)
    seam.invoke_result = ConnectorResult(
        status="completed",
        external_ref="ch-recorded",
        data={"chargeId": "ch-recorded", "status": "stopped"},
        error=None,
    )
    as_caller(SUBMITTER_M2M)
    result = router.handler(
        _create(
            {
                "kind": "charge-stop",
                "orderId": "po-77",
                "orderItemId": "oi-9",
                "billingAccount": {"id": "ba-77", "@type": "BillingAccountRef"},
            }
        ),
        None,
    )
    assert result["statusCode"] == 201
    assert _body(result)["billingAccount"]["id"] == "ba-77"
    row = db_conn.tables["billing_instruction"][0]
    assert row["billing_account_id"] == "ba-77"


def test_charge_stop_with_disagreeing_billing_account_is_409(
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
    """A submitted billingAccount disagreeing with the recorded one is a
    409 StateConflict — no instruction is written (CR-BB-01)."""
    _seed_active_charge(provider)
    as_caller(SUBMITTER_M2M)
    result = router.handler(
        _create(
            {
                "kind": "charge-stop",
                "orderId": "po-77",
                "orderItemId": "oi-9",
                "billingAccount": {"id": "ba-99", "@type": "BillingAccountRef"},
            }
        ),
        None,
    )
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "StateConflict"
    assert "billing_instruction" not in db_conn.tables


def test_charge_stop_without_recorded_account_is_409(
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
    """Defensive: an active state with no recorded billing account cannot
    resolve one — 409 rather than a schema-violating empty reference."""
    _seed_active_charge(provider, billing_account_id="")
    as_caller(SUBMITTER_M2M)
    result = router.handler(
        _create({"kind": "charge-stop", "orderId": "po-77", "orderItemId": "oi-9"}),
        None,
    )
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "StateConflict"
    assert "billing_instruction" not in db_conn.tables
