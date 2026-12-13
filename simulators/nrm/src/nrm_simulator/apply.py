"""The simulator's charge application path (design §9.1–§9.3 — task 7.1).

``POST /v1/charges`` **starts** a charge and ``POST /v1/charge-stops``
**stops** one, both **idempotent on the ``Idempotency-Key``** — a duplicate
with the same key applies nothing and returns the **original** result (the
``IDEM#`` record), so the platform's retries with the same key never
double-bill. A duplicate charge start for the same ``orderItemRef`` under a
*different* key is also guarded: the ``CHARGEIDX#orderitem#`` index resolves
an existing charge and the simulator returns it (exactly one active charge per
order item — the spec's scenario).

The scenario decides the response:

| Scenario             | Charge start                                   | Confirmation                          |
|----------------------|------------------------------------------------|---------------------------------------|
| ``happy``            | ``201`` + the charge                           | signed callback after ``callbackDelayMs`` |
| ``slow``             | high injected latency (beyond the hub's read timeout); the charge **is** applied | a same-key retry returns the original |
| ``reject-charge-start`` | vendor-style ``409`` (non-empty reason), no charge created | none |
| ``late-confirmation``| ``201`` + the charge (active — the poll status read resolves it) | callback after a delay longer than the platform's confirmation deadline |
| ``down``             | vendor-style ``503`` on every data call        | none (no state changes)               |

The seeded RNG derived from ``(seed, scenario, charge_counter, attempt)``
decides injected latencies and failure injection, so the same seed plus the
same scenario replays the same outcome pattern.

**Charge lifecycle.** A charge start creates the charge and reports it in the
``201`` response with status ``pending`` (the acceptance snapshot — the
contract's example); the charge is then **activated** (status ``active``,
``activatedAt`` set) so the hub's poll status read (``GET /v1/charges/{id}``)
resolves it — the polling fallback the ``late-confirmation`` scenario
exercises. The signed callback is the confirmation *notification*, delivered
after ``callbackDelayMs``; its body is the **vendor charge resource**
(``{chargeId, status: "active", activatedAt, …}`` — D5a item 3: the hub
receiver evaluates the operation's ``externalRefPath`` (``$.chargeId``)
against the payload root and validates the response mapping against it). A
charge stop moves the charge to ``stopped`` (``stoppedAt`` set); the stop
response **is** the confirmation (sync completion).

**Lambda mechanics (recorded):** the callback-mode delays are sleeps inside
the invocation (the simulator has no queue and no M2M client — it is a
target, not a client); the function timeout must exceed ``callbackDelayMs``
(the stack sets it). The ``IDEM#`` record is written **before** the sleep, so
a same-key retry during the delay returns the original result immediately.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from nrm_simulator import deps, domain
from nrm_simulator.store import NrmSimulatorStore

__all__ = [
    "ApplyOutcome",
    "start_charge",
    "stop_charge",
]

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


def _vendor_error(code: str, reason: str) -> dict[str, Any]:
    """The vendor-style error body (the data API's error shape — deliberately
    not the TMF ``Error`` schema)."""
    return {"error": {"code": code, "reason": reason}}


def _config(store: NrmSimulatorStore) -> dict[str, Any]:
    config = store.get_config()
    if config is None:
        raise RuntimeError("the simulator is not seeded (the config row is missing)")
    return config


def _account_exists(store: NrmSimulatorStore, account_id: str) -> bool:
    return store.get_account(account_id) is not None


def start_charge(
    body: dict[str, Any],
    *,
    idempotency_key: str,
    correlation_id: str,
    sleep: Callable[[float], None] = time.sleep,
    callback_sender: CallbackSender | None = None,
) -> ApplyOutcome:
    """Apply one charge start (the shared apply path).

    ``sleep`` and ``callback_sender`` are the injectable seams the scenario
    delays and the signed callback use (tests drive them without waiting or
    networking).
    """
    store = deps.get_store()
    config = _config(store)
    scenario = str(config.get("scenario", "happy"))
    seed = str(config.get("seed", "demo-seed-1"))
    latency_ms = int(config.get("latencyMs", 250))
    failure_rate = float(config.get("failureRate", 0.0))
    callback_delay_ms = int(config.get("callbackDelayMs", 500))
    callback_url = config.get("callbackUrl")

    # Idempotency: a duplicate with the same key returns the ORIGINAL result
    # and applies nothing (the spec's "duplicate charge start does not
    # double-bill").
    existing = store.get_idempotency_record(idempotency_key)
    if existing is not None:
        stored_body = existing.get("body")
        return ApplyOutcome(
            status=int(existing.get("status", 201)),
            body=stored_body if isinstance(stored_body, dict) else {},
        )

    # Parse the body (vendor shape — closed).
    billing_account_id = body.get("billingAccountId")
    order_item_ref = body.get("orderItemRef")
    charge_start_date = body.get("chargeStartDate")
    if not isinstance(billing_account_id, str) or not billing_account_id:
        return ApplyOutcome(
            400, _vendor_error("INVALID_REQUEST", "billingAccountId is required")
        )
    if not isinstance(order_item_ref, str) or not order_item_ref:
        return ApplyOutcome(
            400, _vendor_error("INVALID_REQUEST", "orderItemRef is required")
        )
    if not isinstance(charge_start_date, str) or not charge_start_date:
        return ApplyOutcome(
            400, _vendor_error("INVALID_REQUEST", "chargeStartDate is required")
        )
    charge_type = body.get("chargeType") or "recurring"

    # The `down` scenario rejects every data call (no state changes).
    if scenario == "down":
        return ApplyOutcome(
            503,
            _vendor_error(
                "NRM_UNAVAILABLE", "Revenue management system is unavailable"
            ),
        )

    # The `reject-charge-start` scenario rejects with a vendor-style 409
    # (non-empty reason, no charge created).
    if scenario == "reject-charge-start":
        return ApplyOutcome(
            409,
            _vendor_error(
                "CHARGE_START_REJECTED",
                f"Charge start for order item '{order_item_ref}' rejected by the billing system",
            ),
        )

    # The account must exist (an unknown account is a vendor-style 409).
    if not _account_exists(store, billing_account_id):
        return ApplyOutcome(
            409,
            _vendor_error(
                "CHARGE_START_REJECTED",
                f"Account {billing_account_id} does not exist",
            ),
        )

    # The atomic counter (the seeded-RNG derivation input).
    counter = store.increment_charge_counter()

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
        # same key (a new counter → a new RNG draw → the deterministic replay
        # eventually succeeds).
        return ApplyOutcome(
            503,
            _vendor_error(
                "NRM_UNAVAILABLE", "Injected failure (simulator failure rate)"
            ),
        )

    # The duplicate-start guard (a DIFFERENT key): the order-item index
    # resolves an existing charge and the simulator returns it — exactly one
    # active charge per order item (the spec's scenario).
    indexed = store.get_order_item_index(order_item_ref)
    for charge_id in indexed:
        charge = store.get_charge(charge_id)
        if charge is not None and charge.get("status") in ("pending", "active"):
            body_out = _charge_body(charge)
            store.put_idempotency_record(idempotency_key, status=201, body=body_out)
            return ApplyOutcome(201, body_out)

    # Create the charge: deterministic id, reported pending (the acceptance
    # snapshot), then activated so the poll status read resolves it.
    charge_id = domain.deterministic_charge_id(
        seed=seed, order_item_ref=order_item_ref, kind="charge-start"
    )
    now_iso = _now_iso()
    response_body: dict[str, Any] = {
        "chargeId": charge_id,
        "status": "pending",
        "billingAccountId": billing_account_id,
        "orderItemRef": order_item_ref,
        "chargeStartDate": charge_start_date,
        "chargeType": charge_type,
        "createdAt": now_iso,
    }
    # The stored charge is activated (the poll status read resolves it — the
    # `late-confirmation` platform path); the response carries the pending
    # acceptance snapshot (the contract's example).
    stored_charge: dict[str, Any] = {
        "chargeId": charge_id,
        "status": "active",
        "billingAccountId": billing_account_id,
        "orderItemRef": order_item_ref,
        "chargeStartDate": charge_start_date,
        "chargeType": charge_type,
        "activatedAt": now_iso,
    }
    store.put_charge(stored_charge)
    store.write_record(
        {
            "id": charge_id,
            "kind": "charge-start",
            "status": "active",
            "orderItemRef": order_item_ref,
            "billingAccountRef": billing_account_id,
            "idempotencyKey": idempotency_key,
            "createdAt": now_iso,
            "updatedAt": now_iso,
        }
    )
    store.put_idempotency_record(idempotency_key, status=201, body=response_body)

    # The signed callback (the confirmation notification) — happy and
    # late-confirmation deliver it after callbackDelayMs. D5a item 3
    # (BB-DEV-3): the body is the **vendor charge resource** (contract ›
    # Charge) — the hub receiver evaluates the operation's externalRefPath
    # (`$.chargeId`) against the payload ROOT and validates the payload
    # against the response mapping (`startcharge-resp` = {chargeId,
    # status}). The hub→caller delivery envelope
    # ({externalRef, confirmationId, result}) is the hub's OWN delivery
    # shape (delivery.py) and is never sent by a vendor.
    if (
        callback_url
        and callback_sender is not None
        and scenario in ("happy", "late-confirmation")
    ):
        delay_s = callback_delay_ms / 1000.0
        sleep(delay_s)
        callback_sender(_charge_body(stored_charge), delay_s)

    return ApplyOutcome(201, response_body)


def stop_charge(
    body: dict[str, Any],
    *,
    idempotency_key: str,
    correlation_id: str,
    sleep: Callable[[float], None] = time.sleep,
) -> ApplyOutcome:
    """Apply one charge stop (the shared apply path). The response **is** the
    confirmation (sync completion)."""
    store = deps.get_store()
    config = _config(store)
    scenario = str(config.get("scenario", "happy"))
    latency_ms = int(config.get("latencyMs", 250))
    failure_rate = float(config.get("failureRate", 0.0))

    # Idempotency: a duplicate with the same key returns the ORIGINAL result.
    existing = store.get_idempotency_record(idempotency_key)
    if existing is not None:
        stored_body = existing.get("body")
        return ApplyOutcome(
            status=int(existing.get("status", 200)),
            body=stored_body if isinstance(stored_body, dict) else {},
        )

    charge_id = body.get("chargeId")
    if not isinstance(charge_id, str) or not charge_id:
        return ApplyOutcome(
            400, _vendor_error("INVALID_REQUEST", "chargeId is required")
        )

    # The `down` scenario rejects every data call (no state changes).
    if scenario == "down":
        return ApplyOutcome(
            503,
            _vendor_error(
                "NRM_UNAVAILABLE", "Revenue management system is unavailable"
            ),
        )

    # The `reject-charge-start` scenario rejects charge instructions — stops
    # too (the demo switches it back before the stop leg).
    if scenario == "reject-charge-start":
        return ApplyOutcome(
            409,
            _vendor_error(
                "CHARGE_START_REJECTED",
                f"Charge stop for charge '{charge_id}' rejected by the billing system",
            ),
        )

    # The seeded-RNG injection (latency + failure).
    counter = store.increment_charge_counter()
    rng = domain.derive_rng(
        str(config.get("seed", "demo-seed-1")), scenario, counter, attempt=1
    )
    injection = domain.resolve_injection(
        rng, latency_ms=latency_ms, failure_rate=failure_rate
    )
    if injection.latency_ms > 0:
        sleep(injection.latency_ms / 1000.0)
    if injection.fails:
        return ApplyOutcome(
            503,
            _vendor_error(
                "NRM_UNAVAILABLE", "Injected failure (simulator failure rate)"
            ),
        )

    charge = store.get_charge(charge_id)
    if charge is None:
        return ApplyOutcome(
            404, _vendor_error("NOT_FOUND", f"Charge {charge_id} does not exist")
        )
    if charge.get("status") == "stopped":
        return ApplyOutcome(
            409,
            _vendor_error(
                "CHARGE_ALREADY_STOPPED", f"Charge {charge_id} is already stopped"
            ),
        )

    now_iso = _now_iso()
    stopped_charge = {**charge, "status": "stopped", "stoppedAt": now_iso}
    store.update_charge(charge_id, {"status": "stopped", "stoppedAt": now_iso})
    # CR-SIM-01: the stop record gets a DISTINCT id — the start record is
    # keyed on RECORD#<charge_id>, so reusing the charge id here would
    # OVERWRITE the start's history (idempotency key, timestamps, kind). The
    # stop's record id is "<charge_id>#stop"; the charge id stays embedded.
    store.write_record(
        {
            "id": f"{charge_id}#stop",
            "kind": "charge-stop",
            "status": "stopped",
            "orderItemRef": str(charge.get("orderItemRef", "")),
            "billingAccountRef": str(charge.get("billingAccountId", "")),
            "idempotencyKey": idempotency_key,
            "createdAt": now_iso,
            "updatedAt": now_iso,
        }
    )
    response_body = _charge_body(stopped_charge)
    store.put_idempotency_record(idempotency_key, status=200, body=response_body)
    return ApplyOutcome(200, response_body)


def _charge_body(charge: dict[str, Any]) -> dict[str, Any]:
    """The vendor ``Charge`` resource (contract › Charge — closed)."""
    body: dict[str, Any] = {
        "chargeId": charge["chargeId"],
        "status": charge["status"],
        "billingAccountId": charge.get("billingAccountId"),
        "orderItemRef": charge.get("orderItemRef"),
    }
    for key in (
        "chargeStartDate",
        "chargeType",
        "createdAt",
        "activatedAt",
        "stoppedAt",
    ):
        if charge.get(key) is not None:
            body[key] = charge[key]
    return body
