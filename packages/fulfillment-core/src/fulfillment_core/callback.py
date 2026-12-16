"""The single callback delivery path (design §5 — task 5.1; ADR-0021).

One code path for both lanes (the SQS fast lane's ``{workId}`` messages and
the Scheduler backstop scan):

1. read the work; ``callbackState != scheduled`` → no-op (the dedupe guard);
2. **M-1 hardening (threat-model T-5, the build carry-forward): re-check
   ``now >= callbackDueAtMs`` and materialize a terminal status before
   POSTing** — an early-surfacing fast-lane message can never deliver a
   non-terminal callback even if SQS delay semantics were violated or a
   message were injected;
3. read the **current** config: ``callbackUrl`` null → mark ``suppressed``
   (recorded on the work record — a later repoint does not resurrect
   suppressed callbacks);
4. **send-time url_guard, fail closed** (guard failure aborts the send, logs,
   leaves the work ``scheduled`` for the next tick);
5. body = the **vendor work resource verbatim** (``workOrderId`` /
   ``provisioningJobId`` at the root — the hub's ``externalRefPath``;
   ``correlationId`` echoed; ``error`` present on failures);
6. sign per :mod:`fulfillment_core.signing` with the registry entry's
   callback-hmac secret read at delivery time (never logged/cached/returned);
7. POST (no redirects — 3xx surfaces as an error; 10 s timeout) and classify:
   **2xx** → conditional mark ``delivered`` (+ ``deliveredAt``); **4xx** →
   permanent conditional mark ``failed`` with ``lastOutcome``; **5xx/
   timeout/network** → conditional ``attempts + 1``, state stays
   ``scheduled`` → the next backstop tick; after ``SIM_MAX_DELIVERY_ATTEMPTS``
   (5) → ``failed``.

The dispatcher **never raises on delivery failure** (it records instead —
the DLQ is a defect channel, not a retry channel).
"""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from fulfillment_core import deps
from fulfillment_core.accept import work_resource
from fulfillment_core.materialize import materialize
from fulfillment_core.profile import VendorProfile
from fulfillment_core.signing import sign_callback
from fulfillment_core.store import FulfillmentStore, to_iso

__all__ = [
    "DEFAULT_MAX_DELIVERY_ATTEMPTS",
    "DeliveryOutcome",
    "deliver_work",
]

_logger = logging.getLogger(__name__)

#: The attempt bound (design §5; ``SIM_MAX_DELIVERY_ATTEMPTS`` env — 5).
DEFAULT_MAX_DELIVERY_ATTEMPTS = 5

#: The callback POST timeout (design §5 — 10 s).
_CALLBACK_TIMEOUT_S = 10


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Design §5: never follow a redirect — a 3xx surfaces as an error."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


@dataclass(frozen=True)
class DeliveryOutcome:
    """What the delivery path did (recorded by the dispatcher; never raised)."""

    state: str  # delivered | failed | suppressed | scheduled | noop | not-due | guard-aborted
    outcome: str | None = None  # the receiver's answer (e.g. "200", "404", "timeout")


def _registry_callback_secret() -> str:
    """The registry entry's callback secret, read from Secrets Manager at
    run time (never logged, cached or returned — T-8)."""
    secret_id = os.environ.get("SIM_CALLBACK_HMAC_SECRET_ARN", "")
    if not secret_id:
        raise RuntimeError("SIM_CALLBACK_HMAC_SECRET_ARN is required")
    response = deps.get_secrets().get_secret_value(SecretId=secret_id)
    return str(response["SecretString"])


def _record_delivery(
    store: FulfillmentStore,
    work_id: str,
    *,
    state: str,
    attempts: int,
    last_outcome: str | None,
    last_attempt_at: int | None,
    delivered_at: int | None,
    now_ms: int,
) -> None:
    """Mirror the delivery result onto the work record (design §2 — the
    record's stored status is refreshed at terminal writes)."""
    store.update_record(
        work_id,
        {
            "callbackDelivery": {
                "state": state,
                "attempts": attempts,
                "lastOutcome": last_outcome,
                "lastAttemptAt": to_iso(last_attempt_at) if last_attempt_at else None,
                "deliveredAt": to_iso(delivered_at) if delivered_at else None,
            },
            "updatedAt": now_ms,
            "updatedAtIso": to_iso(now_ms),
        },
    )


def deliver_work(
    profile: VendorProfile,
    store: FulfillmentStore,
    work_id: str,
    *,
    now_ms: int | None = None,
    max_attempts: int = DEFAULT_MAX_DELIVERY_ATTEMPTS,
    opener: Any | None = None,
    secret_provider: Any | None = None,
    url_validator: Any | None = None,
) -> DeliveryOutcome:
    """Deliver (or settle) the callback of one work item. **Never raises on
    delivery failure** — every failure is recorded and returned."""
    try:
        return _deliver(
            profile,
            store,
            work_id,
            now_ms=now_ms,
            max_attempts=max_attempts,
            opener=opener,
            secret_provider=secret_provider,
            url_validator=url_validator,
        )
    except Exception as exc:  # noqa: BLE001 — the dispatcher never raises on delivery
        _logger.warning(
            "callback delivery errored (recorded, not raised)",
            extra={"error_type": type(exc).__name__, "work_id": work_id},
        )
        return DeliveryOutcome(state="noop", outcome=type(exc).__name__)


def _deliver(
    profile: VendorProfile,
    store: FulfillmentStore,
    work_id: str,
    *,
    now_ms: int | None,
    max_attempts: int,
    opener: Any | None,
    secret_provider: Any | None,
    url_validator: Any | None,
) -> DeliveryOutcome:
    now = now_ms if now_ms is not None else deps.get_clock()()
    work = store.get_work(work_id)
    if work is None:
        return DeliveryOutcome(state="noop", outcome="unknown-work")

    # 1. The dedupe guard: only a scheduled callback is deliverable.
    if work.get("callbackState") != "scheduled":
        return DeliveryOutcome(state="noop", outcome=str(work.get("callbackState")))

    # 2. M-1 hardening: re-check the due time and materialize a terminal
    #    status BEFORE POSTing — an early-surfacing fast-lane message (queue
    #    injection, visibility-timeout anomaly, SQS delay violation) can never
    #    deliver a non-terminal callback (threat-model T-5).
    plan = work.get("outcomePlan") or {}
    due_at = int(plan.get("callbackDueAtMs") or 0)
    if now < due_at:
        _logger.info(
            "callback not due yet — early message absorbed (M-1 re-check)",
            extra={"work_id": work_id},
        )
        return DeliveryOutcome(state="not-due", outcome="early-message")
    status = materialize(work, now)
    if status not in ("completed", "failed", "cancelled"):
        # Defensive: the callbackDueAt >= terminalAt invariant guarantees a
        # terminal status here; fail closed rather than deliver a non-terminal
        # callback.
        _logger.warning(
            "callback delivery aborted: status is not terminal (M-1 re-check)",
            extra={"work_id": work_id, "status": status},
        )
        return DeliveryOutcome(state="noop", outcome="non-terminal")

    # 3. The CURRENT config at delivery time (a mid-run repoint applies).
    config = store.get_config() or {}
    callback_url = config.get("callbackUrl")
    if not callback_url:
        store.suppress_callback(work_id, now)
        _record_delivery(
            store,
            work_id,
            state="suppressed",
            attempts=int(work.get("callbackAttempts") or 0),
            last_outcome=None,
            last_attempt_at=None,
            delivered_at=None,
            now_ms=now,
        )
        return DeliveryOutcome(state="suppressed", outcome="callbackUrl-unset")

    # 4. Send-time url_guard — fail closed (the work stays scheduled).
    validator = url_validator or deps.get_url_validator()
    try:
        validator(str(callback_url))
    except Exception as exc:  # noqa: BLE001 — the guard fails closed
        _logger.warning(
            "callback aborted: callbackUrl failed the send-time guard",
            extra={"error_type": type(exc).__name__},
        )
        return DeliveryOutcome(state="guard-aborted", outcome="url-guard")

    # 5. The body = the vendor work resource verbatim.
    body = json.dumps(work_resource(profile, work, now))

    # 6. Sign with the registry entry's callback secret (read at delivery).
    secret = (secret_provider or _registry_callback_secret)()
    timestamp, signature = sign_callback(body=body, secret=str(secret))

    # 7. POST (no redirects; 10 s timeout) and classify.
    request = urllib.request.Request(
        str(callback_url),
        data=body.encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Galaxy-Signature": signature,
            "X-Galaxy-Timestamp": timestamp,
            "X-Correlation-Id": str(work.get("correlationId") or ""),
        },
        method="POST",
    )
    active_opener = opener or urllib.request.build_opener(_NoRedirect)
    attempts = int(work.get("callbackAttempts") or 0)
    try:
        with active_opener.open(request, timeout=_CALLBACK_TIMEOUT_S) as response:
            status_code = int(response.status)
    except urllib.error.HTTPError as exc:
        status_code = int(exc.code)
    except (urllib.error.URLError, TimeoutError, OSError):
        status_code = 0  # network/timeout — transient

    if 200 <= status_code < 300:
        attempts += 1
        store.mark_callback_state(
            work_id,
            "delivered",
            attempts=attempts,
            last_outcome=str(status_code),
            delivered=True,
            now_ms=now,
        )
        _record_delivery(
            store,
            work_id,
            state="delivered",
            attempts=attempts,
            last_outcome=str(status_code),
            last_attempt_at=now,
            delivered_at=now,
            now_ms=now,
        )
        return DeliveryOutcome(state="delivered", outcome=str(status_code))

    if 400 <= status_code < 500:
        # Permanent receiver rejection (bad payload, signature mismatch,
        # unregistered system) — retrying cannot help.
        attempts += 1
        store.mark_callback_state(
            work_id,
            "failed",
            attempts=attempts,
            last_outcome=str(status_code),
            now_ms=now,
        )
        _record_delivery(
            store,
            work_id,
            state="failed",
            attempts=attempts,
            last_outcome=str(status_code),
            last_attempt_at=now,
            delivered_at=None,
            now_ms=now,
        )
        return DeliveryOutcome(state="failed", outcome=str(status_code))

    # 5xx / timeout / network — transient: attempts + 1, state stays
    # scheduled → the next backstop tick retries; after the bound → failed.
    attempts += 1
    if attempts >= max_attempts:
        store.mark_callback_state(
            work_id,
            "failed",
            attempts=attempts,
            last_outcome=str(status_code),
            now_ms=now,
        )
        _record_delivery(
            store,
            work_id,
            state="failed",
            attempts=attempts,
            last_outcome=str(status_code),
            last_attempt_at=now,
            delivered_at=None,
            now_ms=now,
        )
        return DeliveryOutcome(state="failed", outcome=str(status_code))
    store.mark_callback_state(
        work_id,
        "scheduled",
        attempts=attempts,
        last_outcome=str(status_code),
        now_ms=now,
    )
    _record_delivery(
        store,
        work_id,
        state="scheduled",
        attempts=attempts,
        last_outcome=str(status_code),
        last_attempt_at=now,
        delivered_at=None,
        now_ms=now,
    )
    return DeliveryOutcome(state="scheduled", outcome=str(status_code))
