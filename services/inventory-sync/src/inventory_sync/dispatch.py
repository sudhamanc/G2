"""Outbound TMF body construction and the dispatch call (design §3.4, §3.2 —
task 3.2).

At dispatch, inventory-sync builds the outbound body from the instruction's
``inventory`` reference (the compact ``InventoryUpdateCreate`` body stored in
``payload``) and stamps the order item reference, the site and the state
mapping — so the submitter never needs the TMF inventory shapes, and the TMF
mapping lives in exactly one testable place:

- **TMF637 v4 ``Product``:** ``status`` active/terminated (the published
  ``ProductStatusType``); the order item reference rides ``productOrderItem[]``;
  the site rides ``place[]``; ``startDate``/``terminationDate``.
- **TMF638 v4 ``Service``:** ``state`` active/terminated (the published
  ``ServiceStateType``); ``serviceOrderItem[]``; ``place[]``;
  ``startDate``/``endDate``.
- **TMF639 v4 ``Resource``:** TMF639 v4 publishes **no** active/terminated
  status vocabulary, so the action maps onto the published fields —
  activation: ``administrativeState: "unlocked"``, ``operationalState:
  "enable"``, ``usageState: "active"``, ``startOperatingDate``; termination:
  ``"shutdown"`` / ``"disable"`` / ``"idle"``, ``endOperatingDate``. The order
  item reference rides a ``resourceCharacteristic`` named ``galaxyOrderItemRef``
  (a Galaxy convention — TMF639 v4 publishes no order-item field).

The **projection and event state stay ``active``/``terminated``** (the spec's
projection vocabulary) regardless of the TMF-native fields. The body is sent
with the instruction's idempotency key through the hub seam so the SoT applies
exactly once (the hub's mapping for these systems is identity).
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from typing import Any

from galaxy_common import db
from galaxy_common.db import Executor
from galaxy_common.events import OutboxRow

from inventory_sync import callback, config, deps, domain, events, repository
from inventory_sync.hub_adapter import (
    ConnectorError,
    ConnectorResult,
    UnknownInventoryTypeError,
    apply_operation,
)

__all__ = [
    "apply_dispatch_result",
    "build_product_body",
    "build_resource_body",
    "build_service_body",
    "build_tmf_body",
    "dispatch_update",
]


def _specification(inventory: dict[str, Any], key: str) -> dict[str, Any]:
    """The type's specification reference (``productSpecification`` /
    ``serviceSpecification`` / ``resourceSpecification``) — passed through
    unchanged (the hub mapping is identity)."""
    spec = inventory.get(key)
    return dict(spec) if isinstance(spec, dict) else {"id": ""}


def _characteristics(inventory: dict[str, Any], key: str) -> list[dict[str, Any]]:
    chars = inventory.get(key)
    if not isinstance(chars, list):
        return []
    return [dict(char) for char in chars if isinstance(char, dict)]


def _stamped_characteristics(
    inventory: dict[str, Any], key: str, update: dict[str, Any]
) -> list[dict[str, Any]]:
    """The caller's characteristics plus the stamped ``galaxyOrderId``
    (the Galaxy convention — the simulator's update records and item index
    key on the order reference, and TMF637/638 publish no order field)."""
    characteristics = _characteristics(inventory, key)
    return [
        *characteristics,
        {
            "name": "galaxyOrderId",
            "valueType": "string",
            "value": str(update["order_id"]),
        },
    ]


def build_product_body(update: dict[str, Any], *, now_iso: str) -> dict[str, Any]:
    """The TMF637 v4 ``Product`` body for the instruction."""
    inventory = update.get("payload", {}).get("inventory", {})
    action = str(update["action"])
    body: dict[str, Any] = {
        "@type": "Product",
        "status": "terminated" if action == "terminate" else "active",
        "productSpecification": _specification(inventory, "productSpecification"),
        "productOrderItem": [{"id": str(update["order_item_id"])}],
        "productCharacteristic": _stamped_characteristics(
            inventory, "productCharacteristic", update
        ),
    }
    if inventory.get("productSerialNumber"):
        body["productSerialNumber"] = inventory["productSerialNumber"]
    if update.get("inventory_item_id"):
        body["id"] = update["inventory_item_id"]
    if update.get("site_id"):
        body["place"] = [{"id": update["site_id"], "role": "install"}]
    if action == "terminate":
        body["terminationDate"] = now_iso
    else:
        body["startDate"] = now_iso
    return body


def build_service_body(update: dict[str, Any], *, now_iso: str) -> dict[str, Any]:
    """The TMF638 v4 ``Service`` body for the instruction."""
    inventory = update.get("payload", {}).get("inventory", {})
    action = str(update["action"])
    body: dict[str, Any] = {
        "@type": "Service",
        "state": "terminated" if action == "terminate" else "active",
        "serviceSpecification": _specification(inventory, "serviceSpecification"),
        "serviceOrderItem": [{"id": str(update["order_item_id"])}],
        "serviceCharacteristic": _stamped_characteristics(
            inventory, "serviceCharacteristic", update
        ),
    }
    if inventory.get("serviceType"):
        body["serviceType"] = inventory["serviceType"]
    if update.get("inventory_item_id"):
        body["id"] = update["inventory_item_id"]
    if update.get("site_id"):
        body["place"] = [{"id": update["site_id"], "role": "install"}]
    if action == "terminate":
        body["endDate"] = now_iso
    else:
        body["startDate"] = now_iso
    return body


def build_resource_body(update: dict[str, Any], *, now_iso: str) -> dict[str, Any]:
    """The TMF639 v4 ``Resource`` body for the instruction — the action maps
    onto the published administrative/operational/usage states (the design
    §1/§3.4 mapping); the order item reference rides the ``galaxyOrderItemRef``
    characteristic."""
    inventory = update.get("payload", {}).get("inventory", {})
    action = str(update["action"])
    if action == "terminate":
        states = {
            "administrativeState": "shutdown",
            "operationalState": "disable",
            "usageState": "idle",
        }
        date_field, date_value = "endOperatingDate", now_iso
    else:
        states = {
            "administrativeState": "unlocked",
            "operationalState": "enable",
            "usageState": "active",
        }
        date_field, date_value = "startOperatingDate", now_iso
    body: dict[str, Any] = {
        "@type": "Resource",
        **states,
        "resourceSpecification": _specification(inventory, "resourceSpecification"),
        "resourceCharacteristic": [
            *_characteristics(inventory, "resourceCharacteristic"),
            {
                "name": "galaxyOrderItemRef",
                "valueType": "string",
                "value": str(update["order_item_id"]),
            },
            {
                "name": "galaxyOrderId",
                "valueType": "string",
                "value": str(update["order_id"]),
            },
        ],
        date_field: date_value,
    }
    if update.get("inventory_item_id"):
        body["id"] = update["inventory_item_id"]
    if update.get("site_id"):
        body["place"] = {"id": update["site_id"], "role": "install"}
    return body


def build_tmf_body(update: dict[str, Any], *, now_iso: str) -> dict[str, Any]:
    """The outbound TMF body for the instruction, by inventory type."""
    inventory_type = str(update["inventory_type"])
    if inventory_type == "product":
        return build_product_body(update, now_iso=now_iso)
    if inventory_type == "service":
        return build_service_body(update, now_iso=now_iso)
    return build_resource_body(update, now_iso=now_iso)


def dispatch_update(update: dict[str, Any], *, correlation_id: str) -> ConnectorResult:
    """One dispatch attempt through the hub seam: the TMF body is built here
    and sent with the instruction's idempotency key (the SoT applies exactly
    once) to the instruction's assigned system (stamped at submission — a
    later assignment switch does not redirect an in-flight instruction). The
    apply operation is selected by the instruction's ``inventory_type`` (D2
    ruling — per-type operations; a type with no declared operation is a
    non-retryable configuration error)."""
    try:
        operation = apply_operation(str(update["inventory_type"]))
    except UnknownInventoryTypeError as exc:
        return ConnectorResult(
            status="failed",
            external_ref=None,
            data=None,
            error=ConnectorError(
                retryable=False, code="config-error", message=str(exc)
            ),
        )
    now_iso = datetime.now(UTC).isoformat()
    body = build_tmf_body(update, now_iso=now_iso)
    seam = deps.get_hub_seam()
    return seam.invoke(
        system_id=str(update["assigned_system_id"]),
        operation=operation,
        payload=body,
        idempotency_key=str(update["idempotency_key"]),
        correlation_id=correlation_id,
    )


# --------------------------------------------------------------------------
# ConnectorResult handling (design §3.2 — the four outcome transitions)
# --------------------------------------------------------------------------


def _backoff_seconds(policy: config.RetryConfig, attempts: int) -> float:
    """The jittered (±20%) backoff for the given attempt count."""
    ceiling = policy.backoff_for(attempts)
    return ceiling * random.uniform(0.8, 1.2)


def apply_dispatch_result(
    update: dict[str, Any], result: ConnectorResult, *, correlation_id: str
) -> str:
    """Apply one dispatch outcome to the instruction (the shared path used by
    the accept inline dispatch, the operator retry and the sweeper's
    re-dispatch). Returns the resulting state label for the caller's log:

    - ``completed`` → the shared guarded confirmation (guard ``accepted`` on
      the inline path, ``sent`` on the retry/sweeper path) — one transaction
      with the projection + **two** outbox rows;
    - ``accepted`` → ``accepted → sent`` (external ref, deadline) or, from
      ``sent``, the deadline extension (a re-dispatch re-established the
      wait — no event: the state does not change);
    - ``failed`` retryable → the instruction **stays** in its current state
      with the bumped attempt count and the backoff deadline (the sweeper
      re-dispatches);
    - ``failed`` permanent → guarded ``→ failed`` + fallout + event.
    """
    policy = config.retry_config()
    now = datetime.now(UTC)
    update_id = str(update["id"])
    current_state = str(update["state"])

    if result.status == "completed":
        data = result.data or {}
        confirmation_id = str(
            data.get("confirmationId") or result.external_ref or f"inline-{update_id}"
        )
        callback.apply_confirmation(
            update,
            confirmation_id=confirmation_id,
            guard_state=current_state,  # "accepted" inline, "sent" retry/poll
            correlation_id=correlation_id,
            # Persist the SoT reference on the instruction (REV-IS-3): the
            # inline sync-completed path confirms a row whose external_ref
            # is still NULL, and the state-change events carry the SoT item
            # id (design §8) instead of falling back to the projection id.
            external_ref=result.external_ref,
        )
        return domain.CONFIRMED

    if result.status == "accepted":
        if not result.external_ref:
            # A 202 without an external reference is malformed — treat it as
            # a retryable failure (the sweeper re-dispatches).
            result = ConnectorResult(
                status="failed",
                external_ref=None,
                data=None,
                error=ConnectorError(
                    retryable=True,
                    code="malformed-accepted",
                    message="accepted result carried no externalRef",
                ),
            )
        else:
            external_ref = str(result.external_ref)
            attempts = int(update["attempts"]) + 1

            def work(conn: Executor) -> list[OutboxRow]:
                if current_state == domain.ACCEPTED:
                    applied = repository.mark_sent(
                        conn,
                        update_id,
                        external_ref=external_ref,
                        sent_at=now,
                        confirm_by=now
                        + timedelta(seconds=policy.confirmation_timeout_s),
                        attempts=attempts,
                    )
                    if not applied:
                        return []
                    # The event is built from the COMMITTED row (REV-IS-2):
                    # the in-hand dict is the pre-transition snapshot (it
                    # lacks externalRef and carries the pre-increment
                    # attempts) — reload inside the transaction.
                    committed = repository.load_update(conn, update_id) or update
                    row = events.write_state_change_event(
                        conn,
                        update=committed,
                        state=domain.SENT,
                        correlation_id=correlation_id,
                    )
                    return [row]
                # From `sent`: a re-dispatch re-established the wait — extend
                # the deadline, no event (the state does not change).
                repository.extend_deadline(
                    conn,
                    update_id,
                    attempts=attempts,
                    confirm_by=now + timedelta(seconds=policy.confirmation_timeout_s),
                    expected_state=domain.SENT,
                )
                return []

            rows = db.transaction(work, provider=deps.get_provider())
            events.publish_rows(rows, provider=deps.get_provider())
            return domain.SENT

    # failed — classify per §3.5.
    error = result.error
    error_dict: dict[str, Any] = (
        {"retryable": error.retryable, "code": error.code, "message": error.message}
        if error is not None
        else {}
    )
    last_error = (
        error.message if error is not None and error.message else "dispatch failed"
    )
    if domain.classify_error(error_dict or None):
        attempts = int(update["attempts"]) + 1
        confirm_by = now + timedelta(seconds=_backoff_seconds(policy, attempts))

        def work_retryable(conn: Executor) -> None:
            repository.record_retryable_failure(
                conn,
                update_id,
                attempts=attempts,
                confirm_by=confirm_by,
                last_error=last_error,
                expected_state=current_state,
            )

        db.transaction(work_retryable, provider=deps.get_provider())
        return current_state  # stays accepted/sent — the sweeper retries

    callback.mark_instruction_failed(
        update, last_error=last_error, correlation_id=correlation_id
    )
    return domain.FAILED
