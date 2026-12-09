"""Unit tests for the charge application path (task 7.1) — the spec scenarios:
"Seeded billing account accepts a charge start", "Charge stop terminates the
charge", "Duplicate charge start does not double-bill", "Reject scenario
produces fallout-inducing rejections", "Down scenario makes billing calls
fail" and the different-key duplicate-start guard."""

from __future__ import annotations

from nrm_simulator import apply
from nrm_simulator.store import NrmSimulatorStore

_CHARGE_START = {
    "billingAccountId": "ba-77",
    "orderItemRef": "oi-9",
    "chargeStartDate": "2026-12-01",
    "chargeType": "recurring",
}


def _no_sleep(seconds: float) -> None:
    pass


def _start(
    store: NrmSimulatorStore, body: dict, key: str = "key-1"
) -> apply.ApplyOutcome:
    return apply.start_charge(
        body, idempotency_key=key, correlation_id="corr-1", sleep=_no_sleep
    )


# ==========================================================================
# Seeded billing account accepts a charge start
# ==========================================================================


def test_seeded_account_accepts_charge_start(store: NrmSimulatorStore) -> None:
    outcome = _start(store, _CHARGE_START)
    assert outcome.status == 201
    assert outcome.body["chargeId"]
    assert outcome.body["status"] == "pending"  # the acceptance snapshot
    assert outcome.body["orderItemRef"] == "oi-9"
    # The charge is retrievable by id and active (the poll status read).
    charge = store.get_charge(outcome.body["chargeId"])
    assert charge is not None
    assert charge["status"] == "active"
    assert charge["orderItemRef"] == "oi-9"
    assert charge["billingAccountId"] == "ba-77"


def test_unknown_account_is_rejected(store: NrmSimulatorStore) -> None:
    outcome = _start(store, {**_CHARGE_START, "billingAccountId": "ba-99"})
    assert outcome.status == 409
    assert outcome.body["error"]["code"] == "CHARGE_START_REJECTED"


def test_missing_required_field_is_400(store: NrmSimulatorStore) -> None:
    outcome = _start(store, {"billingAccountId": "ba-77"})  # no orderItemRef
    assert outcome.status == 400
    assert outcome.body["error"]["code"] == "INVALID_REQUEST"


# ==========================================================================
# Charge stop terminates the charge
# ==========================================================================


def test_charge_stop_terminates_the_charge(store: NrmSimulatorStore) -> None:
    start = _start(store, _CHARGE_START)
    charge_id = start.body["chargeId"]
    stop = apply.stop_charge(
        {"chargeId": charge_id},
        idempotency_key="key-stop",
        correlation_id="corr-1",
        sleep=_no_sleep,
    )
    assert stop.status == 200
    assert stop.body["status"] == "stopped"
    assert stop.body["stoppedAt"]
    # A subsequent status read returns the stopped status.
    charge = store.get_charge(charge_id)
    assert charge is not None and charge["status"] == "stopped"


def test_stop_unknown_charge_is_404(store: NrmSimulatorStore) -> None:
    stop = apply.stop_charge(
        {"chargeId": "ch-nope"},
        idempotency_key="key-stop",
        correlation_id="corr-1",
        sleep=_no_sleep,
    )
    assert stop.status == 404
    assert stop.body["error"]["code"] == "NOT_FOUND"


def test_stop_already_stopped_is_409(store: NrmSimulatorStore) -> None:
    start = _start(store, _CHARGE_START)
    charge_id = start.body["chargeId"]
    apply.stop_charge(
        {"chargeId": charge_id},
        idempotency_key="key-stop-1",
        correlation_id="corr-1",
        sleep=_no_sleep,
    )
    second = apply.stop_charge(
        {"chargeId": charge_id},
        idempotency_key="key-stop-2",
        correlation_id="corr-1",
        sleep=_no_sleep,
    )
    assert second.status == 409
    assert second.body["error"]["code"] == "CHARGE_ALREADY_STOPPED"


# ==========================================================================
# Duplicate charge start does not double-bill
# ==========================================================================


def test_duplicate_key_returns_the_original(store: NrmSimulatorStore) -> None:
    """The spec's scenario: the same charge start with the same key returns
    the original charge and holds exactly one charge for the order item."""
    first = _start(store, _CHARGE_START, key="key-1")
    duplicate = _start(store, _CHARGE_START, key="key-1")
    assert duplicate.status == 201
    assert duplicate.body == first.body  # the original result
    # Exactly one charge for oi-9.
    _charges, total = store.list_charges(order_item_ref="oi-9")
    assert total == 1


def test_different_key_duplicate_start_returns_existing(
    store: NrmSimulatorStore,
) -> None:
    """The different-key duplicate-start guard: the order-item index resolves
    the existing charge and the simulator returns it (exactly one active
    charge per order item)."""
    first = _start(store, _CHARGE_START, key="key-1")
    second = _start(store, _CHARGE_START, key="key-2")
    assert second.status == 201
    assert second.body["chargeId"] == first.body["chargeId"]
    _charges, total = store.list_charges(order_item_ref="oi-9")
    assert total == 1  # still exactly one


# ==========================================================================
# Reject scenario produces fallout-inducing rejections
# ==========================================================================


def test_reject_scenario_rejects_with_vendor_error(
    store: NrmSimulatorStore,
) -> None:
    store.put_config({"scenario": "reject-charge-start"})
    outcome = _start(store, _CHARGE_START)
    assert outcome.status == 409
    assert outcome.body["error"]["code"] == "CHARGE_START_REJECTED"
    assert outcome.body["error"]["reason"]  # non-empty
    # No charge created.
    _charges, total = store.list_charges(order_item_ref="oi-9")
    assert total == 0


def test_reject_scenario_rejects_stops_too(store: NrmSimulatorStore) -> None:
    store.put_config({"scenario": "reject-charge-start"})
    stop = apply.stop_charge(
        {"chargeId": "ch-x"},
        idempotency_key="key-stop",
        correlation_id="corr-1",
        sleep=_no_sleep,
    )
    assert stop.status == 409


# ==========================================================================
# Down scenario makes billing calls fail
# ==========================================================================


def test_down_scenario_rejects_every_call(store: NrmSimulatorStore) -> None:
    store.put_config({"scenario": "down"})
    start = _start(store, _CHARGE_START)
    assert start.status == 503
    assert start.body["error"]["code"] == "NRM_UNAVAILABLE"
    stop = apply.stop_charge(
        {"chargeId": "ch-x"},
        idempotency_key="key-stop",
        correlation_id="corr-1",
        sleep=_no_sleep,
    )
    assert stop.status == 503
    # No state changes.
    _charges, total = store.list_charges()
    assert total == 0


# ==========================================================================
# Idempotency record written before the callback delay
# ==========================================================================


def test_idempotency_record_written_before_callback(
    store: NrmSimulatorStore,
) -> None:
    """The IDEM record is written before the callback sleep, so a same-key
    retry during the delay returns the original result immediately."""
    sleeps: list[float] = []
    callbacks: list[dict] = []

    def record_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    def record_callback(payload: dict, delay: float) -> None:
        callbacks.append(payload)

    store.put_config({"callbackUrl": "https://hub.example.com/callbacks/nrm-simulator"})
    outcome = apply.start_charge(
        _CHARGE_START,
        idempotency_key="key-1",
        correlation_id="corr-1",
        sleep=record_sleep,
        callback_sender=record_callback,
    )
    assert outcome.status == 201
    # The callback was sent (happy scenario, callbackUrl configured).
    assert len(callbacks) == 1
    # D5a item 3: the callback body is the vendor charge resource — chargeId
    # at the payload root (the hub receiver's externalRefPath $.chargeId).
    assert callbacks[0]["chargeId"] == outcome.body["chargeId"]
    assert callbacks[0]["status"] == "active"
    # A same-key retry returns the original without re-applying.
    retry = apply.start_charge(
        _CHARGE_START,
        idempotency_key="key-1",
        correlation_id="corr-1",
        sleep=record_sleep,
        callback_sender=record_callback,
    )
    assert retry.body == outcome.body
    assert len(callbacks) == 1  # the retry did not re-send the callback


def test_callback_payload_is_the_vendor_charge_resource(
    store: NrmSimulatorStore,
) -> None:
    """D5a item 3 (BB-DEV-3): the charge-start callback body is the **vendor
    charge resource** — ``chargeId`` at the payload ROOT (the hub receiver
    evaluates the operation's ``externalRefPath`` ``$.chargeId`` against the
    payload root and validates the ``startcharge-resp`` response mapping
    ``{chargeId, status}`` against it), ``status: "active"`` and
    ``activatedAt`` set, closed per the contract's ``Charge`` schema
    (``additionalProperties: false``). The hub→caller delivery envelope
    (``{externalRef, confirmationId, result}`` — the hub's own delivery
    shape) is NEVER sent: it extracts no ``chargeId`` and the receiver
    answers 400 MissingExternalRef."""
    callbacks: list[dict] = []

    store.put_config({"callbackUrl": "https://hub.example.com/callbacks/nrm-simulator"})
    outcome = apply.start_charge(
        _CHARGE_START,
        idempotency_key="key-cb-shape",
        correlation_id="corr-1",
        sleep=_no_sleep,
        callback_sender=lambda payload, delay: callbacks.append(payload),
    )
    assert outcome.status == 201
    assert len(callbacks) == 1
    payload = callbacks[0]
    # chargeId at the ROOT — the receiver's externalRefPath resolves.
    assert payload["chargeId"] == outcome.body["chargeId"]
    assert payload["status"] == "active"
    assert payload["activatedAt"]
    # The vendor Charge resource shape (contract › Charge): the required
    # fields are present …
    assert {"chargeId", "status", "billingAccountId", "orderItemRef"} <= set(payload)
    # … no delivery-envelope keys …
    assert not {"externalRef", "confirmationId", "result"} & set(payload)
    # … and no keys outside the closed Charge schema.
    assert set(payload) <= {
        "chargeId",
        "status",
        "billingAccountId",
        "orderItemRef",
        "chargeStartDate",
        "chargeType",
        "createdAt",
        "activatedAt",
        "stoppedAt",
    }


def test_late_confirmation_callback_payload_is_the_vendor_charge_resource(
    store: NrmSimulatorStore,
) -> None:
    """The ``late-confirmation`` scenario delivers the same vendor charge
    resource body (the callback leg is scenario-independent in shape)."""
    callbacks: list[dict] = []
    store.put_config(
        {
            "scenario": "late-confirmation",
            "callbackUrl": "https://hub.example.com/callbacks/nrm-simulator",
        }
    )
    outcome = apply.start_charge(
        _CHARGE_START,
        idempotency_key="key-cb-late",
        correlation_id="corr-1",
        sleep=_no_sleep,
        callback_sender=lambda payload, delay: callbacks.append(payload),
    )
    assert outcome.status == 201
    assert len(callbacks) == 1
    assert callbacks[0]["chargeId"] == outcome.body["chargeId"]
    assert callbacks[0]["status"] == "active"
    assert not {"externalRef", "confirmationId", "result"} & set(callbacks[0])
