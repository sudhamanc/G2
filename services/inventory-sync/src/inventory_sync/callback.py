"""The HMAC callback receiver and the shared guarded confirmation transaction
(design §4.2, §3.6 — task 4.6).

**The receiver** (``POST /callbacks/inventory-sync`` — the integration hub's
delivery target for ``accepted`` dispatch completions):

- verifies ``X-Galaxy-Signature`` = HMAC-SHA256 over
  ``"<X-Galaxy-Timestamp>.<raw body>"`` with the **receiver** secret
  (``galaxy/dev/inventory-sync/callback-hmac`` — held only by the hub/stub,
  which signs, and this function, which verifies; TM-IS-01 split: the
  simulator and any live SoT never hold it);
- 5-minute replay window, **constant-time comparison**
  (:func:`hmac.compare_digest`);
- missing/malformed/mismatched/expired → 401 ``InvalidSignature`` logged with
  the correlation id, no state change;
- unknown ``externalRef`` → 404 logged;
- redelivery → no-op 200 (the guarded transition finds the instruction already
  ``confirmed``).

**The shared guarded confirmation transaction** (:func:`apply_confirmation`)
is the single confirmation path all three sources converge on (sync response,
signed callback, sweeper poll): the guarded ``sent → confirmed`` transition
(the inline dispatch path guards ``accepted``) in one transaction with the
projection upsert, fallout resolution and **two** outbox rows. A guarded
confirmation finding the instruction ``cancelled`` records the divergence
(TM-IS-02): structured log + ``InventorySyncDivergence`` metric + fallout item
``sot-applied-instruction-cancelled`` naming the order item and system — no
projection change, no state-change event, no-op 200 to the caller.
"""

from __future__ import annotations

import hashlib
import hmac
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from galaxy_common import db
from galaxy_common.db import Executor
from galaxy_common.events import OutboxRow
from galaxy_common.handler import TmfRequest, TmfResponse, tmf_handler
from galaxy_common.observability import get_correlation, setup_observability
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from inventory_sync import deps, domain, events, repository

__all__ = [
    "CALLBACK_HMAC_SECRET_NAME",
    "CONFIRMATION_REPLAY_WINDOW_S",
    "ConfirmationOutcome",
    "apply_confirmation",
    "callback_handler",
    "verify_callback_signature",
]

_observability = setup_observability()
_logger = _observability.logger
_metrics = _observability.metrics

#: The **receiver** callback HMAC secret (Secrets Manager). Held only by the
#: hub/stub (signs leg 2) and the inventory-sync API function (verifies);
#: the simulator/live SoT never holds it (TM-IS-01 split).
CALLBACK_HMAC_SECRET_NAME = "galaxy/dev/inventory-sync/callback-hmac"

#: The replay window (design §4.2): signatures older than this are rejected.
CONFIRMATION_REPLAY_WINDOW_S = 300.0

#: The divergence fallout reason (TM-IS-02).
DIVERGENCE_REASON = "sot-applied-instruction-cancelled"


@dataclass(frozen=True)
class ConfirmationOutcome:
    """What one confirmation delivery produced:

    - ``applied`` — this delivery applied the confirmation;
    - ``divergence`` — the instruction was ``cancelled`` while the SoT had
      applied the update (recorded, never dropped silently);
    - ``conflict`` — the instruction moved to another state (the caller maps
      it to a 409).
    """

    applied: bool
    instruction_id: str
    divergence: bool = False
    conflict: bool = False


# --------------------------------------------------------------------------
# Signature verification
# --------------------------------------------------------------------------


def _receiver_secret() -> str:
    """The receiver callback secret, read from Secrets Manager at run time
    (never logged, cached or returned)."""
    secret_id = os.environ.get(
        "GALAXY_CALLBACK_HMAC_SECRET_ARN", CALLBACK_HMAC_SECRET_NAME
    )
    response = deps.get_secrets().get_secret_value(SecretId=secret_id)
    return str(response["SecretString"])


def verify_callback_signature(
    *, signature: str | None, timestamp: str | None, raw_body: str | None
) -> None:
    """Raise :class:`TmfApiError` (401 ``InvalidSignature``) unless the
    callback carries a valid, fresh, constant-time-verified signature."""
    invalid = TmfApiError(
        TmfErrorKind.AUTHENTICATION,
        reason="InvalidSignature",
        message="Callback signature is missing, malformed or outside the replay window",
    )
    if not signature or not timestamp or raw_body is None:
        raise invalid
    # The timestamp is part of the signed input; parse it for the replay
    # window (a malformed timestamp is a malformed signature).
    try:
        # Python 3.11+ parses the trailing "Z" natively.
        signed_at = datetime.fromisoformat(timestamp)
    except ValueError:
        raise invalid from None
    if signed_at.tzinfo is None:
        signed_at = signed_at.replace(tzinfo=UTC)
    age_s = (datetime.now(UTC) - signed_at).total_seconds()
    if age_s > CONFIRMATION_REPLAY_WINDOW_S or age_s < -CONFIRMATION_REPLAY_WINDOW_S:
        raise invalid
    expected = hmac.new(
        _receiver_secret().encode("utf-8"),
        f"{timestamp}.{raw_body}".encode(),
        hashlib.sha256,
    ).hexdigest()
    # TM-IS/T-9: constant-time comparison — never ``==``.
    if not hmac.compare_digest(expected, signature):
        raise invalid


# --------------------------------------------------------------------------
# The shared guarded confirmation transaction (design §3.6)
# --------------------------------------------------------------------------


def apply_confirmation(
    update: dict[str, Any],
    *,
    confirmation_id: str,
    guard_state: str,
    correlation_id: str,
    external_ref: str | None = None,
) -> ConfirmationOutcome:
    """Apply one confirmation through the guarded transition.

    ``guard_state`` is ``"sent"`` (the callback/sync/poll path) or
    ``"accepted"`` (the inline dispatch completed synchronously). One
    transaction: the guarded state update, the projection update, the open
    fallout resolution and the two outbox rows. ``external_ref`` (the SoT's
    item id from the dispatch result) is stamped on the instruction when
    given — the inline sync-completed path confirms a row whose external
    reference was never established (REV-IS-3) — and the state-change
    events carry it (design §8: the type event's ``id`` is the SoT item
    id). Post-commit: publish (failure absorbed) and the divergence
    recording when the instruction was ``cancelled`` (TM-IS-02).
    """
    update_id = str(update["id"])
    confirmed_at = datetime.now(UTC)
    confirmed_state = domain.target_projection_state(str(update["action"]))
    site_sentinel = str(update.get("site_id") or "")
    # The event bodies are built from the committed facts: when the
    # confirmation carries the SoT reference and the in-hand row does not,
    # merge it in (the state-change event's id must be the SoT item id,
    # design §8 — never fall back to the projection entry id).
    event_update = update
    if external_ref and not update.get("external_ref"):
        event_update = {**update, "external_ref": external_ref}

    def work(
        conn: Executor,
    ) -> tuple[ConfirmationOutcome, list[OutboxRow]]:
        if guard_state == "sent":
            applied = repository.confirm_from_sent(
                conn,
                update_id,
                confirmation_id=confirmation_id,
                confirmed_at=confirmed_at,
                external_ref=external_ref,
            )
        else:
            applied = repository.confirm_from_accepted(
                conn,
                update_id,
                confirmation_id=confirmation_id,
                confirmed_at=confirmed_at,
                external_ref=external_ref,
            )
        if applied:
            entry = repository.load_projection_by_grain(
                conn,
                order_id=str(update["order_id"]),
                order_item_id=str(update["order_item_id"]),
                site_id=site_sentinel,
                inventory_type=str(update["inventory_type"]),
            )
            if entry is None:
                entry_id = repository.upsert_projection_pending(
                    conn,
                    order_id=str(update["order_id"]),
                    order_item_id=str(update["order_item_id"]),
                    site_id=site_sentinel,
                    inventory_type=str(update["inventory_type"]),
                    in_flight_update_id=update_id,
                )
            else:
                entry_id = str(entry["id"])
            repository.confirm_projection(
                conn,
                order_id=str(update["order_id"]),
                order_item_id=str(update["order_item_id"]),
                site_id=site_sentinel,
                inventory_type=str(update["inventory_type"]),
                state=confirmed_state,
                last_confirmed_at=confirmed_at,
            )
            repository.resolve_open_fallout(conn, update_id)
            rows = events.write_confirmation_events(
                conn,
                update=event_update,
                projection_entry_id=entry_id,
                confirmed_state=confirmed_state,
                confirmed_at=confirmed_at.isoformat(),
                correlation_id=correlation_id,
            )
            return ConfirmationOutcome(True, update_id), rows

        # The guard lost the race: re-read against the fresh state.
        fresh = repository.load_update(conn, update_id)
        if fresh is None:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        if fresh["state"] == domain.CONFIRMED:
            # A redelivered confirmation: no-op (no second projection change,
            # no second event).
            return ConfirmationOutcome(False, update_id), []
        if fresh["state"] == domain.CANCELLED:
            # TM-IS-02 divergence: the SoT applied the update while Galaxy
            # cancelled it — recorded, never dropped silently.
            repository.insert_fallout(
                conn,
                update_id=update_id,
                order_id=fresh.get("order_id"),
                order_item_id=str(fresh["order_item_id"]),
                system_id=str(fresh["assigned_system_id"]),
                reason=DIVERGENCE_REASON,
            )
            return ConfirmationOutcome(False, update_id, divergence=True), []
        return ConfirmationOutcome(False, update_id, conflict=True), []

    outcome, rows = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(rows, provider=deps.get_provider())
    if outcome.divergence:
        _logger.error(
            "source of truth applied an update for a cancelled instruction",
            extra={
                "instruction_id": update_id,
                "order_item_id": update.get("order_item_id"),
                "system_id": update.get("assigned_system_id"),
                "reason": DIVERGENCE_REASON,
            },
        )
        _metrics.add_metric("InventorySyncDivergence", "Count", 1)
    return outcome


def mark_instruction_failed(
    update: dict[str, Any], *, last_error: str, correlation_id: str
) -> bool:
    """The shared failure path (design §3.2/§3.5): guarded
    ``accepted|sent → failed`` + fallout item + ``InventoryUpdateState
    ChangeEvent(failed, lastError)`` + the projection's in-flight reference
    cleared — one transaction; the confirmed state is never changed. Used by
    the inline dispatch (non-retryable), the sweeper (policy exhausted) and
    the callback receiver (failed result, non-retryable). Returns whether the
    guarded transition applied (False = a lost race — a clean no-op)."""
    update_id = str(update["id"])

    def work(conn: Executor) -> tuple[bool, list[OutboxRow]]:
        applied = repository.mark_failed(
            conn, update_id, last_error=last_error, expected_state=str(update["state"])
        )
        if not applied:
            return False, []
        repository.insert_fallout(
            conn,
            update_id=update_id,
            order_id=update.get("order_id"),
            order_item_id=str(update["order_item_id"]),
            system_id=str(update["assigned_system_id"]),
            reason=last_error,
        )
        repository.clear_projection_in_flight(conn, update_id)
        row = events.write_state_change_event(
            conn,
            update=update,
            state=domain.FAILED,
            correlation_id=correlation_id,
            last_error=last_error,
        )
        return True, [row]

    applied, rows = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(rows, provider=deps.get_provider())
    return applied


# --------------------------------------------------------------------------
# The receiver handler (POST /callbacks/inventory-sync)
# --------------------------------------------------------------------------


def _callback_core(request: TmfRequest) -> TmfResponse:
    """The callback receiver's core: verify the HMAC, correlate the
    confirmation, run the shared guarded transition."""
    verify_callback_signature(
        signature=request.headers.get("x-galaxy-signature"),
        timestamp=request.headers.get("x-galaxy-timestamp"),
        raw_body=request.raw_body,
    )
    body = request.json
    if body is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="A JSON request body is required",
        )
    external_ref = body.get("externalRef")
    confirmation_id = body.get("confirmationId")
    result = body.get("result")
    if (
        not isinstance(external_ref, str)
        or not external_ref
        or not isinstance(confirmation_id, str)
        or not confirmation_id
        or not isinstance(result, dict)
        or result.get("status") not in ("confirmed", "failed")
    ):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="Callback body must carry externalRef, confirmationId and result.status",
        )
    correlation = get_correlation()
    correlation_id = correlation.correlation_id if correlation else ""

    update = db.transaction(
        lambda conn: repository.load_update_by_external_ref(conn, external_ref),
        provider=deps.get_provider(),
    )
    if update is None:
        # The adoption branch (design › Adoption lifecycle): the external ref
        # is looked up **first** in inventory_update, **then** in
        # adoption_entry (state ``dispatched``).
        entry = db.transaction(
            lambda conn: repository.load_adoption_entry_by_external_ref(
                conn, external_ref
            ),
            provider=deps.get_provider(),
        )
        if entry is not None:
            return _adoption_callback_result(
                entry,
                confirmation_id=confirmation_id,
                result=result,
                correlation_id=correlation_id,
            )
        # Unknown external reference: rejected and logged (404).
        _logger.warning(
            "callback externalRef matches no instruction",
            extra={"external_ref_present": True},
        )
        raise TmfApiError(TmfErrorKind.NOT_FOUND)

    if str(result["status"]) == "confirmed":
        outcome = apply_confirmation(
            update,
            confirmation_id=confirmation_id,
            guard_state="sent",
            correlation_id=correlation_id,
        )
        if outcome.conflict:
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="StateConflict",
                message="Confirmation conflicts with the instruction's current state",
            )
        return TmfResponse(
            200,
            {"applied": outcome.applied, "instructionId": outcome.instruction_id},
        )

    # A failed result: classified like an invoke failure (design §3.5).
    error = result.get("error") if isinstance(result.get("error"), dict) else None
    error_dict: dict[str, Any] = dict(error) if error else {}
    if "status" not in error_dict and isinstance(error_dict.get("code"), str):
        error_dict["status"] = error_dict["code"]
    if domain.classify_error(error_dict or None):
        # Retryable: the instruction stays `sent` for the sweeper's retry.
        _logger.info(
            "callback reported a retryable failure; the sweeper will retry",
            extra={"instruction_id": update["id"]},
        )
        return TmfResponse(200, {"applied": False, "instructionId": update["id"]})
    last_error = str(error_dict.get("message") or "Source of truth reported failure")
    mark_instruction_failed(
        update, last_error=last_error, correlation_id=correlation_id
    )
    return TmfResponse(200, {"applied": False, "instructionId": update["id"]})


#: The callback route is **HMAC-authenticated, not JWT** (design §5): the
#: handler factory's auth requirement is satisfied by ``exempt=True`` (the
#: route is deliberately not JWT-protected — the HMAC verification inside the
#: core is its authentication, code-reviewed against §8.6).
callback_handler = tmf_handler(
    _callback_core,
    handler_name="inventorySync.callback",
    exempt=True,
)


def _adoption_callback_result(
    entry: dict[str, Any],
    *,
    confirmation_id: str,
    result: dict[str, Any],
    correlation_id: str,
) -> TmfResponse:
    """The adoption branch of the callback receiver (design › Adoption
    lifecycle): the external ref matched a dispatched adoption entry.

    A confirmed result runs the shared guarded confirmation (confirmation-id
    idempotency — a redelivery is a no-op); a confirmation landing on a
    **cancelled** batch takes the divergence record (log + metric + fallout
    item — never applied, never dropped). A failed result is classified like
    an invoke failure: retryable → the sweeper retries; permanent → guarded
    ``failed`` + fallout + rollup."""
    from inventory_sync import adoption

    entry_id = str(entry["id"])
    if str(result["status"]) == "confirmed":
        outcome = adoption.apply_adoption_confirmation(
            entry,
            confirmation_id=confirmation_id,
            guard_state="dispatched",
            correlation_id=correlation_id,
        )
        if outcome.divergence:
            return TmfResponse(200, {"applied": False, "adoptionEntryId": entry_id})
        if outcome.conflict:
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="StateConflict",
                message="Confirmation conflicts with the adoption entry's current state",
            )
        return TmfResponse(
            200, {"applied": outcome.applied, "adoptionEntryId": entry_id}
        )

    # A failed result: classified like an invoke failure (design §3.5).
    error = result.get("error") if isinstance(result.get("error"), dict) else None
    error_dict: dict[str, Any] = dict(error) if error else {}
    if "status" not in error_dict and isinstance(error_dict.get("code"), str):
        error_dict["status"] = error_dict["code"]
    if domain.classify_error(error_dict or None):
        # Retryable: the entry stays `dispatched` for the sweeper's retry.
        _logger.info(
            "adoption callback reported a retryable failure; the sweeper will retry",
            extra={"adoption_entry_id": entry_id},
        )
        return TmfResponse(200, {"applied": False, "adoptionEntryId": entry_id})
    last_error = str(error_dict.get("message") or "Source of truth reported failure")
    adoption.mark_adoption_entry_failed_path(
        entry, last_error=last_error, correlation_id=correlation_id
    )
    return TmfResponse(200, {"applied": False, "adoptionEntryId": entry_id})
