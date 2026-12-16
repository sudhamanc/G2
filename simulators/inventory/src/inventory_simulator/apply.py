"""The simulator's apply path (design §9 — task 7.1).

``POST`` **applies** an update: create-or-update semantics keyed on the order
item reference (an activation creates the inventory item; a termination
updates the existing one), and **idempotent on the ``Idempotency-Key``** — a
duplicate update with the same key applies nothing and returns the **original**
result (the ``IDEM#`` record). Every received update is recorded (the update
history). The scenario decides the response:

| Scenario         | Apply response                         | Confirmation                                            |
|------------------|----------------------------------------|---------------------------------------------------------|
| ``happy-path``   | ``201`` + the item (sync) / ``202`` + externalRef (callback) | in the response, or via the signed callback after ``callbackDelayMs`` |
| ``reject``       | TMF-shaped ``409`` naming the reason   | none (nothing applied)                                  |
| ``timeout``      | no response within the read timeout (the update **is** applied) | a same-key retry returns the original result |
| ``late-confirm`` | ``202`` immediately                    | applies + confirms after ``callbackDelayMs`` (the polling fallback retrieves the confirmation in the meantime) |

The seeded RNG derived from ``(seed, scenario, update_counter, attempt)``
decides injected latencies and failure injection, so the same seed plus the
same scenario replays the same outcome pattern.

**Lambda mechanics (recorded):** the callback-mode and ``late-confirm``
delays are sleeps inside the invocation (the simulator has no queue and no
M2M client — it is a target, not a client); the function timeout must exceed
``callbackDelayMs`` (the stack sets it). The ``IDEM#`` record is written
**before** the sleep, so a same-key retry during the delay returns the
original result immediately.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from inventory_simulator import deps, domain
from inventory_simulator.store import InventorySimulatorStore

__all__ = [
    "REJECT_MESSAGE",
    "TIMEOUT_SCENARIO_SLEEP_S",
    "ApplyOutcome",
    "apply_update",
    "build_adoption_item",
    "build_item",
]

#: The ``timeout`` scenario sleeps past the platform's read timeout (the
#: update is applied; the caller's retry with the same key gets the original
#: result). Injectable for tests.
TIMEOUT_SCENARIO_SLEEP_S = 35.0

#: The reject scenario's TMF-shaped rejection reason.
REJECT_MESSAGE = "Update rejected: the inventory item is blocked for this operation"

#: The injectable callback sender: ``(payload, delay_s) -> None``. In
#: production it signs and POSTs to the configured callbackUrl (the router
#: wires it); in tests it records.
CallbackSender = Callable[[dict[str, Any], float], None]


@dataclass(frozen=True)
class ApplyOutcome:
    """What one apply produced: the HTTP status + body."""

    status: int
    body: dict[str, Any]


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def build_item(
    inventory_type: str,
    *,
    item_id: str,
    parsed: domain.ParsedUpdate,
    body: dict[str, Any],
    now_iso: str,
) -> dict[str, Any]:
    """The inventory item in the family's TMF shape, stamped with the
    deterministic id and the order item reference."""
    base_path = {
        "product": "/tmf-api/productInventory/v4/product",
        "service": "/tmf-api/serviceInventory/v4/service",
        "resource": "/tmf-api/resourceInventoryManagement/v4/resource",
    }[inventory_type]
    item: dict[str, Any] = {
        "id": item_id,
        "href": f"{base_path}/{item_id}",
        "@type": {"product": "Product", "service": "Service", "resource": "Resource"}[
            inventory_type
        ],
        "inventoryType": inventory_type,
        "orderId": parsed.order_id,
        "orderItemId": parsed.order_item_id,
        "siteId": parsed.site_id or None,
        "createdAt": now_iso,
        "updatedAt": now_iso,
    }
    if inventory_type == "product":
        item["status"] = "terminated" if parsed.action == "terminate" else "active"
        item["productSpecification"] = body.get("productSpecification")
        item["productCharacteristic"] = body.get("productCharacteristic")
        # The order item reference rides the published TMF637 field (the
        # retrieval scenario: the item shows its order item reference).
        item["productOrderItem"] = [{"id": parsed.order_item_id}]
        if parsed.site_id:
            item["place"] = [{"id": parsed.site_id, "role": "install"}]
        if parsed.action == "terminate":
            item["terminationDate"] = now_iso
        else:
            item["startDate"] = now_iso
    elif inventory_type == "service":
        item["state"] = "terminated" if parsed.action == "terminate" else "active"
        item["serviceSpecification"] = body.get("serviceSpecification")
        item["serviceCharacteristic"] = body.get("serviceCharacteristic")
        item["serviceOrderItem"] = [{"id": parsed.order_item_id}]
        if parsed.site_id:
            item["place"] = [{"id": parsed.site_id, "role": "install"}]
        if parsed.action == "terminate":
            item["endDate"] = now_iso
        else:
            item["startDate"] = now_iso
    else:
        if parsed.action == "terminate":
            item["administrativeState"] = "shutdown"
            item["operationalState"] = "disable"
            item["usageState"] = "idle"
            item["endOperatingDate"] = now_iso
        else:
            item["administrativeState"] = "unlocked"
            item["operationalState"] = "enable"
            item["usageState"] = "active"
            item["startOperatingDate"] = now_iso
        item["resourceSpecification"] = body.get("resourceSpecification")
        item["resourceCharacteristic"] = body.get("resourceCharacteristic")
        if isinstance(body.get("place"), dict):
            item["place"] = body.get("place")
    return item


def _config(store: InventorySimulatorStore) -> dict[str, Any]:
    config = store.get_config()
    if config is None:
        raise RuntimeError("the simulator is not seeded (the config row is missing)")
    return config


def _write_update(
    store: InventorySimulatorStore,
    *,
    update_id: str,
    inventory_type: str,
    parsed: domain.ParsedUpdate,
    idempotency_key: str,
    state: str,
    scenario: str,
    body: dict[str, Any],
    response_status: int,
    response: Any,
    now_iso: str,
    confirmed_at: str | None = None,
) -> None:
    store.write_update(
        {
            "id": update_id,
            "inventoryType": inventory_type,
            "action": parsed.action,
            "orderId": parsed.order_id,
            "orderItemId": parsed.order_item_id,
            "siteId": parsed.site_id or None,
            "idempotencyKey": idempotency_key,
            "state": state,
            "scenario": scenario,
            "attempts": 1,
            "requestPayload": body,
            "responseStatus": response_status,
            "response": response,
            "confirmedAt": confirmed_at,
            "createdAt": now_iso,
            "updatedAt": now_iso,
        }
    )


def apply_update(
    inventory_type: str,
    body: dict[str, Any],
    *,
    idempotency_key: str,
    correlation_id: str,
    sleep: Callable[[float], None] = time.sleep,
    callback_sender: CallbackSender | None = None,
) -> ApplyOutcome:
    """Apply one update (the shared apply path for all three families).

    ``sleep`` and ``callback_sender`` are the injectable seams the scenario
    delays and the signed callback use (tests drive them without waiting or
    networking).
    """
    store = deps.get_store()
    config = _config(store)
    scenario = str(config.get("scenario", "happy-path"))
    seed = str(config.get("seed", "demo-seed-1"))
    latency_ms = int(config.get("latencyMs", 50))
    failure_rate = float(config.get("failureRate", 0.0))
    callback_delay_ms = int(config.get("callbackDelayMs", 2000))
    completion_mode = str(config.get("completionMode", "sync"))
    callback_url = config.get("callbackUrl")

    # The atomic counter (the seeded-RNG derivation input).
    counter = store.increment_update_counter()

    # Idempotency: a duplicate with the same key returns the ORIGINAL result
    # and applies nothing (the spec's "duplicate update is applied once").
    existing = store.get_idempotency_record(idempotency_key)
    if existing is not None:
        stored_body = existing.get("body")
        return ApplyOutcome(
            status=int(existing.get("status", 201)),
            body=stored_body if isinstance(stored_body, dict) else {},
        )

    # Parse the body (action + order item reference + site) — or detect an
    # **adoption create** (the batch-reference keying tuple; the adoption body
    # carries no order item reference — design › Simulator read surface).
    adoption = domain.parse_adoption_body(
        inventory_type, body, idempotency_key=idempotency_key
    )
    if adoption is not None:
        return _apply_adoption_create(
            inventory_type,
            body,
            adoption=adoption,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            seed=seed,
            scenario=scenario,
            callback_delay_ms=callback_delay_ms,
            completion_mode=completion_mode,
            callback_url=callback_url,
            sleep=sleep,
            callback_sender=callback_sender,
        )
    try:
        parsed = domain.apply_scenario_body(inventory_type, body)
    except ValueError as exc:
        return ApplyOutcome(
            status=400,
            body={
                "code": "400",
                "reason": "InvalidInput",
                "message": str(exc),
                "status": "400",
            },
        )

    # The seeded-RNG injection (latency + failure injection — deterministic
    # per (seed, scenario, counter, attempt)).
    rng = domain.derive_rng(seed, scenario, counter, attempt=1)
    injection = domain.resolve_injection(
        rng, latency_ms=latency_ms, failure_rate=failure_rate
    )
    if injection.latency_ms > 0:
        sleep(injection.latency_ms / 1000.0)
    if injection.fails:
        # An injected failure (the configured failure rate): a retryable 503.
        # No IDEM record and no application — the platform retries with the
        # same key (a new counter → a new RNG draw → the deterministic
        # replay eventually succeeds).
        return ApplyOutcome(
            status=503,
            body={
                "code": "503",
                "reason": "ServiceUnavailable",
                "message": "Injected failure (simulator failure rate)",
                "status": "503",
            },
        )

    item_id = domain.deterministic_item_id(
        seed=seed,
        inventory_type=inventory_type,
        order_id=parsed.order_id,
        order_item_id=parsed.order_item_id,
        site_id=parsed.site_id,
    )
    now_iso = _now_iso()
    update_id = f"upd-{uuid.uuid4()}"

    # The reject scenario: a TMF-shaped 409, nothing applied.
    if scenario == "reject":
        error_body = {
            "code": "409",
            "reason": "StateConflict",
            "message": REJECT_MESSAGE,
            "status": "409",
        }
        _write_update(
            store,
            update_id=update_id,
            inventory_type=inventory_type,
            parsed=parsed,
            idempotency_key=idempotency_key,
            state="rejected",
            scenario=scenario,
            body=body,
            response_status=409,
            response=error_body,
            now_iso=now_iso,
        )
        # NO idempotency record for a non-2xx result: a rejected update was
        # never applied, so the spec's "applied exactly once" guarantee does
        # not bind it, and the operator-retry scenario requires a re-attempt
        # with the same key to re-process (not replay a cached 409). Only 2xx
        # successes are cached (the happy-path/timeout/late-confirm arms).
        return ApplyOutcome(status=409, body=error_body)

    # The late-confirm scenario: immediate 202; the item is applied +
    # confirmed AFTER the delay (the contract: "applies + confirms after
    # callbackDelayMs") — the polling fallback retrieves the confirmation in
    # the meantime. The IDEM record is written before the sleep so a
    # same-key retry during the delay returns the original result.
    if scenario == "late-confirm":
        accepted = {"externalRef": item_id, "status": "accepted"}
        _write_update(
            store,
            update_id=update_id,
            inventory_type=inventory_type,
            parsed=parsed,
            idempotency_key=idempotency_key,
            state="pending",
            scenario=scenario,
            body=body,
            response_status=202,
            response=accepted,
            now_iso=now_iso,
        )
        store.put_idempotency_record(idempotency_key, status=202, body=accepted)
        delay_s = callback_delay_ms / 1000.0
        sleep(delay_s)
        applied_at = _now_iso()
        item = build_item(
            inventory_type,
            item_id=item_id,
            parsed=parsed,
            body=body,
            now_iso=applied_at,
        )
        store.put_item(inventory_type, item)
        store.put_order_item_index(
            inventory_type,
            parsed.order_id,
            parsed.order_item_id,
            parsed.site_id,
            item_id,
        )
        store.update_update(
            update_id,
            {"state": "applied", "confirmedAt": applied_at, "updatedAt": applied_at},
        )
        if callback_url and callback_sender is not None:
            callback_sender(
                {
                    "externalRef": item_id,
                    "confirmationId": update_id,
                    "result": {"status": "confirmed", "completedAt": applied_at},
                },
                0.0,
            )
        return ApplyOutcome(status=202, body=accepted)

    # The happy path and the timeout scenario apply the item now.
    item = build_item(
        inventory_type, item_id=item_id, parsed=parsed, body=body, now_iso=now_iso
    )
    store.put_item(inventory_type, item)
    store.put_order_item_index(
        inventory_type, parsed.order_id, parsed.order_item_id, parsed.site_id, item_id
    )

    if scenario == "timeout":
        # The update IS applied (durably); the response is withheld past the
        # read timeout — the caller's retry with the same key gets the
        # original result (the IDEM record below).
        _write_update(
            store,
            update_id=update_id,
            inventory_type=inventory_type,
            parsed=parsed,
            idempotency_key=idempotency_key,
            state="applied",
            scenario=scenario,
            body=body,
            response_status=201,
            response=item,
            now_iso=now_iso,
            confirmed_at=now_iso,
        )
        store.put_idempotency_record(idempotency_key, status=201, body=item)
        sleep(TIMEOUT_SCENARIO_SLEEP_S)
        return ApplyOutcome(status=201, body=item)

    # happy-path.
    if completion_mode == "callback":
        accepted = {"externalRef": item_id, "status": "accepted"}
        _write_update(
            store,
            update_id=update_id,
            inventory_type=inventory_type,
            parsed=parsed,
            idempotency_key=idempotency_key,
            state="applied",
            scenario=scenario,
            body=body,
            response_status=202,
            response=accepted,
            now_iso=now_iso,
            confirmed_at=now_iso,
        )
        store.put_idempotency_record(idempotency_key, status=202, body=accepted)
        if callback_url and callback_sender is not None:
            delay_s = callback_delay_ms / 1000.0
            sleep(delay_s)
            callback_sender(
                {
                    "externalRef": item_id,
                    "confirmationId": update_id,
                    "result": {"status": "confirmed", "completedAt": now_iso},
                },
                delay_s,
            )
        return ApplyOutcome(status=202, body=accepted)

    # sync mode: the item is the confirmation.
    _write_update(
        store,
        update_id=update_id,
        inventory_type=inventory_type,
        parsed=parsed,
        idempotency_key=idempotency_key,
        state="applied",
        scenario=scenario,
        body=body,
        response_status=201,
        response=item,
        now_iso=now_iso,
        confirmed_at=now_iso,
    )
    store.put_idempotency_record(idempotency_key, status=201, body=item)
    return ApplyOutcome(status=201, body=item)


# --------------------------------------------------------------------------
# Adoption creates (add-installed-base-read-and-adopt — design › Simulator
# read surface): the apply surface accepts adoption creates keyed on the
# batch-reference tuple ``(seed, inventoryType, batchRef, entryIndex,
# siteId)``; ``galaxyCustomerId`` is extracted from the characteristics into
# the held item's customer index (the read filter); the same idempotency
# semantics hold (a duplicate per-entry key applies nothing, returns the
# original result); a failed/rejected entry is never held as adopted.
# --------------------------------------------------------------------------


def build_adoption_item(
    inventory_type: str,
    *,
    item_id: str,
    adoption: domain.ParsedAdoption,
    idempotency_key: str,
    body: dict[str, Any],
    now_iso: str,
) -> dict[str, Any]:
    """The held item for one adoption create — the applied TMF body
    (characteristics included: ``galaxyAdoptionBatchId`` rides it, so the
    installed-base read returns adopted entries with their adoption
    reference) + the customer index + the adoption keying."""
    base_path = {
        "product": "/tmf-api/productInventory/v4/product",
        "service": "/tmf-api/serviceInventory/v4/service",
        "resource": "/tmf-api/resourceInventoryManagement/v4/resource",
    }[inventory_type]
    item: dict[str, Any] = {
        "id": item_id,
        "href": f"{base_path}/{item_id}",
        "@type": {
            "product": "Product",
            "service": "Service",
            "resource": "Resource",
        }[inventory_type],
        "inventoryType": inventory_type,
        "customerId": adoption.customer_id or None,
        "orderId": adoption.batch_ref,
        "orderItemId": idempotency_key,
        "siteId": adoption.site_id or None,
        "createdAt": now_iso,
        "updatedAt": now_iso,
    }
    if inventory_type == "product":
        item["status"] = body.get("status") or "active"
        item["productSpecification"] = body.get("productSpecification")
        item["productCharacteristic"] = body.get("productCharacteristic")
        if body.get("place"):
            item["place"] = body.get("place")
        item["startDate"] = body.get("startDate") or now_iso
    elif inventory_type == "service":
        item["state"] = body.get("state") or "active"
        item["serviceSpecification"] = body.get("serviceSpecification")
        item["serviceCharacteristic"] = body.get("serviceCharacteristic")
        if body.get("place"):
            item["place"] = body.get("place")
        item["startDate"] = body.get("startDate") or now_iso
    else:
        item["administrativeState"] = body.get("administrativeState") or "unlocked"
        item["operationalState"] = body.get("operationalState") or "enable"
        item["usageState"] = body.get("usageState") or "active"
        item["resourceSpecification"] = body.get("resourceSpecification")
        item["resourceCharacteristic"] = body.get("resourceCharacteristic")
        if isinstance(body.get("place"), dict):
            item["place"] = body.get("place")
        item["startOperatingDate"] = body.get("startOperatingDate") or now_iso
    return item


def _apply_adoption_create(
    inventory_type: str,
    body: dict[str, Any],
    *,
    adoption: domain.ParsedAdoption,
    idempotency_key: str,
    correlation_id: str,
    seed: str,
    scenario: str,
    callback_delay_ms: int,
    completion_mode: str,
    callback_url: Any,
    sleep: Callable[[float], None],
    callback_sender: CallbackSender | None,
) -> ApplyOutcome:
    """Apply one adoption create through the scenario branches (the same
    semantics as the instruction path: ``reject`` → TMF 409 nothing held;
    ``timeout`` → applied, response withheld; ``late-confirm`` → 202 + delayed
    apply; ``happy-path`` → apply + confirm)."""
    del correlation_id  # the apply path records the key, not the correlation
    store = deps.get_store()
    item_id = domain.deterministic_adoption_item_id(
        seed=seed,
        inventory_type=inventory_type,
        batch_ref=adoption.batch_ref,
        entry_index=adoption.entry_index,
        site_id=adoption.site_id,
    )
    now_iso = _now_iso()
    update_id = f"upd-{uuid.uuid4()}"
    # The update-record keying: the batch reference rides ``orderId`` and the
    # per-entry idempotency key rides ``orderItemId`` (the simulator's
    # internal history — the read surface never uses it).
    record_parsed = domain.ParsedUpdate(
        action="activate",
        order_id=adoption.batch_ref,
        order_item_id=idempotency_key,
        site_id=adoption.site_id,
    )

    if scenario == "reject":
        # A rejected entry is NEVER held as adopted (the spec's scenario):
        # nothing applied, no idempotency record (the operator retry
        # re-processes with the same key).
        error_body = {
            "code": "409",
            "reason": "StateConflict",
            "message": REJECT_MESSAGE,
            "status": "409",
        }
        _write_update(
            store,
            update_id=update_id,
            inventory_type=inventory_type,
            parsed=record_parsed,
            idempotency_key=idempotency_key,
            state="rejected",
            scenario=scenario,
            body=body,
            response_status=409,
            response=error_body,
            now_iso=now_iso,
        )
        return ApplyOutcome(status=409, body=error_body)

    item = build_adoption_item(
        inventory_type,
        item_id=item_id,
        adoption=adoption,
        idempotency_key=idempotency_key,
        body=body,
        now_iso=now_iso,
    )

    if scenario == "late-confirm":
        accepted = {"externalRef": item_id, "status": "accepted"}
        _write_update(
            store,
            update_id=update_id,
            inventory_type=inventory_type,
            parsed=record_parsed,
            idempotency_key=idempotency_key,
            state="pending",
            scenario=scenario,
            body=body,
            response_status=202,
            response=accepted,
            now_iso=now_iso,
        )
        store.put_idempotency_record(idempotency_key, status=202, body=accepted)
        sleep(callback_delay_ms / 1000.0)
        applied_at = _now_iso()
        store.put_item(inventory_type, item)
        store.update_update(
            update_id,
            {"state": "applied", "confirmedAt": applied_at, "updatedAt": applied_at},
        )
        if callback_url and callback_sender is not None:
            callback_sender(
                {
                    "externalRef": item_id,
                    "confirmationId": update_id,
                    "result": {"status": "confirmed", "completedAt": applied_at},
                },
                0.0,
            )
        return ApplyOutcome(status=202, body=accepted)

    # happy-path and timeout apply the item now.
    store.put_item(inventory_type, item)

    if scenario == "timeout":
        _write_update(
            store,
            update_id=update_id,
            inventory_type=inventory_type,
            parsed=record_parsed,
            idempotency_key=idempotency_key,
            state="applied",
            scenario=scenario,
            body=body,
            response_status=201,
            response=item,
            now_iso=now_iso,
            confirmed_at=now_iso,
        )
        store.put_idempotency_record(idempotency_key, status=201, body=item)
        sleep(TIMEOUT_SCENARIO_SLEEP_S)
        return ApplyOutcome(status=201, body=item)

    if completion_mode == "callback":
        accepted = {"externalRef": item_id, "status": "accepted"}
        _write_update(
            store,
            update_id=update_id,
            inventory_type=inventory_type,
            parsed=record_parsed,
            idempotency_key=idempotency_key,
            state="applied",
            scenario=scenario,
            body=body,
            response_status=202,
            response=accepted,
            now_iso=now_iso,
            confirmed_at=now_iso,
        )
        store.put_idempotency_record(idempotency_key, status=202, body=accepted)
        if callback_url and callback_sender is not None:
            delay_s = callback_delay_ms / 1000.0
            sleep(delay_s)
            callback_sender(
                {
                    "externalRef": item_id,
                    "confirmationId": update_id,
                    "result": {"status": "confirmed", "completedAt": now_iso},
                },
                delay_s,
            )
        return ApplyOutcome(status=202, body=accepted)

    # sync mode: the item is the confirmation.
    _write_update(
        store,
        update_id=update_id,
        inventory_type=inventory_type,
        parsed=record_parsed,
        idempotency_key=idempotency_key,
        state="applied",
        scenario=scenario,
        body=body,
        response_status=201,
        response=item,
        now_iso=now_iso,
        confirmed_at=now_iso,
    )
    store.put_idempotency_record(idempotency_key, status=201, body=item)
    return ApplyOutcome(status=201, body=item)
