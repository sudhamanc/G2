"""Completion delivery and the delivery sweeper (design §4.4/§4.5; task 5.4).

**Fast path** (from the receiver, same Lambda invocation): resolve the
caller's ``hub_caller`` row → signed ``POST {callback_url}`` with body
``{externalRef, confirmationId, result}``; ``X-Galaxy-Signature`` =
HMAC-SHA256 over ``"<X-Galaxy-Timestamp>.<raw body>"`` with the caller's
**receiver secret** (``galaxy/dev/<caller>/callback-hmac`` — the caller's
stack owns it; the hub's grant covers the registered ARNs explicitly, D12)
and ``X-Galaxy-Timestamp`` = epoch seconds. 2xx → ``delivered=true``;
non-2xx/timeout → leave ``delivered=false``, ``nextAttemptAt = now +
backoff`` — the sweeper retries.

**``confirmationId``**: UUIDv4 generated **at completion time**, stored on
the row and **stable across redeliveries** (the sweeper re-sends the same
body); the caller's dedupe contract is on ``externalRef``.

**Delivery sweeper** (Scheduler, 1-minute cadence): scan undelivered
completions and retry with bounded backoff (initial 60 s, coefficient 2, cap
30 min, max 10 attempts — ``GALAXY_DELIVERY_*`` env), then
``HubDeliveryExhausted`` metric + structured log, row left for audit (TTL
bounds it).

**Durable completion primitive** (§4.5) — for ``mode='durable'`` rows only:
``send_durable_execution_callback_success/failure`` with the ``callbackId``
and ``{kind: "result", …}`` (or the classified failure). **The hub routes on
``hub_caller.mode``, never on the request (F-06):** an http-mode row never
completes a durable wait. Inert until change 6 seeds a durable ``hub_caller``
row.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any

from aws_lambda_powertools import Metrics
from galaxy_common.jsonsafe import json_default

from integration_hub import deps
from integration_hub.correlation import CorrelationStore

__all__ = [
    "delivery_sweeper_handler",
    "handler",
    "route_completion",
    "sign_payload",
]

_metrics = Metrics()


def sign_payload(*, secret: str, timestamp: str, body: bytes) -> str:
    """The HMAC-SHA256 signature over ``"<timestamp>.<raw body>"`` (hex)."""
    canonical = f"{timestamp}.{body.decode('utf-8')}".encode()
    return hmac.new(secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()


def _receiver_secret(caller_row: dict[str, Any]) -> str:
    """Fetch the caller's receiver secret (the hub's grant covers the
    registered ARNs explicitly — D12). Never logged."""
    arn = caller_row.get("receiver_secret_arn")
    if not arn:
        raise RuntimeError("caller row carries no receiver secret ARN")
    response = deps.get_secrets_client().get_secret_value(SecretId=str(arn))
    return str(response.get("SecretString", ""))


def _delivery_body(row: dict[str, Any]) -> bytes:
    """The stable delivery body: ``{externalRef, confirmationId, result}`` —
    the sweeper re-sends the **same** body (the confirmationId is stable).

    The ``result`` carries the completion **state** (``status: "confirmed"`` —
    a receiver completion is by definition the confirmation; the hub's poll
    uses the same canonical states) around the mapped data: callers verify
    ``result.status`` (the delivered billing-bridge and inventory-sync
    receivers' ``CallbackConfirmation`` contract — ``status`` required,
    ``data`` optional). deploy-2 (board m-1063): the raw correlation result
    (``{data: …}``) carries no state, so the caller rejected the delivery."""
    external_ref = row["pk"].split("#", 1)[1] if "#" in str(row.get("pk", "")) else ""
    stored_result = row.get("result", {})
    result: dict[str, Any] = {"status": "confirmed"}
    if isinstance(stored_result, dict):
        result.update(stored_result)
    else:
        result["data"] = stored_result
    body = {
        "externalRef": external_ref,
        "confirmationId": row.get("confirmationId", ""),
        "result": result,
    }
    # default=json_default: defense-in-depth for Decimal numbers (BB-DEV-5) —
    # the store's read boundary already coerces them.
    return json.dumps(body, sort_keys=True, default=json_default).encode("utf-8")


def _caller_row(row: dict[str, Any]) -> dict[str, Any]:
    """The caller's ``hub_caller`` row for the completion (the row's caller
    component was recorded at invoke time)."""
    component = str(row.get("caller", ""))

    def work(conn: Any) -> dict[str, Any] | None:
        from integration_hub import repository

        return repository.load_caller_by_component(conn, component)

    from galaxy_common import db

    caller = db.transaction(work, provider=deps.get_provider())
    if caller is None:
        raise RuntimeError(f"caller '{component}' is not registered")
    return caller


def route_completion(
    *,
    system_id: str,
    external_ref: str,
    row: dict[str, Any],
) -> bool:
    """Route one completion to its caller (the fast path and the sweeper
    share this). Returns True when the delivery succeeded (``delivered``
    marked) — False leaves the row for the sweeper's bounded retry.

    **F-06:** the durable completion path runs **only** for rows whose
    ``mode`` came from a ``hub_caller`` row with ``mode='durable'`` at invoke
    time; an http-mode caller's request-supplied ``callbackId`` can never
    complete a durable wait.
    """
    store = CorrelationStore(
        table=deps.get_correlation_table(),
        ttl_days=deps.get_config().correlation_ttl_days,
    )
    mode = row.get("mode")
    if mode == "durable":
        callback_id = row.get("callbackId")
        if not callback_id:
            # A durable-mode row without a callbackId cannot be completed —
            # leave it for audit (TTL bounds it).
            return False
        result = row.get("result", {})
        payload = json.dumps(
            {
                "kind": "result",
                "externalRef": external_ref,
                "confirmationId": row.get("confirmationId", ""),
                "data": result.get("data"),
                "error": result.get("error"),
            },
            default=json_default,  # Decimal-safe (BB-DEV-5).
        ).encode("utf-8")
        client = deps.get_lambda_client()
        client.send_durable_execution_callback_success(
            CallbackId=str(callback_id), Result=payload
        )
        store.mark_delivered(system_id=system_id, external_ref=external_ref)
        return True

    # http mode: the signed POST to the caller's registered URL.
    caller_row = _caller_row(row)
    callback_url = caller_row.get("callback_url")
    if not callback_url:
        return False
    body = _delivery_body(row)
    timestamp = str(int(time.time()))
    try:
        secret = _receiver_secret(caller_row)
    except Exception:  # noqa: BLE001 - a delivery failure must never break the
        return False  # receiver; the sweeper retries the row (design §4.4).
    headers = {
        "Content-Type": "application/json",
        "X-Galaxy-Timestamp": timestamp,
        "X-Galaxy-Signature": sign_payload(
            secret=secret, timestamp=timestamp, body=body
        ),
    }
    status, _response = deps.get_poster()(str(callback_url), body, headers)
    if 200 <= status < 300:
        store.mark_delivered(system_id=system_id, external_ref=external_ref)
        return True
    return False


def _backoff_s(config: Any, attempts: int) -> float:
    """The bounded backoff: initial 60 s, coefficient 2, cap 30 min."""
    initial: float = float(config.delivery_backoff_initial_s)
    cap: float = float(config.delivery_backoff_max_s)
    delay: float = initial * (2 ** max(0, attempts - 1))
    return min(delay, cap)


def delivery_sweeper_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """The delivery sweeper (Scheduler, 1-minute cadence): scan undelivered
    completions, retry with bounded backoff, then metric + log (the row is
    left for audit — TTL bounds it)."""
    from galaxy_common.observability import new_correlation_id, use_correlation

    with use_correlation(new_correlation_id()):
        config = deps.get_config()
        store = CorrelationStore(
            table=deps.get_correlation_table(), ttl_days=config.correlation_ttl_days
        )
        rows = store.scan_undelivered(now=time.time())
        retried = 0
        exhausted = 0
        for row in rows:
            pk = str(row.get("pk", ""))
            if "#" not in pk:
                continue
            system_id, external_ref = pk.split("#", 1)
            attempts = int(row.get("deliveryAttempts", 0)) + 1
            try:
                delivered = route_completion(
                    system_id=system_id, external_ref=external_ref, row=row
                )
            except Exception:  # noqa: BLE001 - the sweeper must keep going
                delivered = False  # when one row's delivery fails.
            if delivered:
                retried += 1
                continue
            if attempts >= config.delivery_max_attempts:
                exhausted += 1
                _metrics.add_metric("HubDeliveryExhausted", "Count", 1)
                # The row is left for audit (TTL bounds it); no further retry.
                continue
            store.record_delivery_failure(
                system_id=system_id,
                external_ref=external_ref,
                attempts=attempts,
                next_attempt_at=time.time() + _backoff_s(config, attempts),
            )
        return {"retried": retried, "exhausted": exhausted, "scanned": len(rows)}


#: The stack wires ``integration_hub.delivery.handler`` (design §8.1) — this
#: alias matches the Lambda handler string (board m-0343).
handler = delivery_sweeper_handler
