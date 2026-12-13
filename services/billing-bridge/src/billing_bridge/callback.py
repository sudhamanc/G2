"""The HMAC callback receiver and the shared guarded confirmation/failure
transactions (design §5.4, §3.4, §3.5 — task 4.6).

**The receiver** (``POST /callbacks/billing-bridge`` — the integration hub's
delivery target for ``accepted`` dispatch completions):

- verifies ``X-Galaxy-Signature`` = HMAC-SHA256 over
  ``"<X-Galaxy-Timestamp>.<raw body>"`` with the **receiver** secret
  (``galaxy/dev/billing-bridge/callback-hmac`` — held only by the hub, which
  signs, and this function, which verifies; TM-IS-01 split: the NRM simulator
  never holds it — it signs its callback to the hub's receiver with the
  registry entry's callback secret);
- 5-minute replay window, **constant-time comparison**
  (:func:`hmac.compare_digest`);
- missing/malformed/mismatched/expired → 401 ``InvalidSignature`` logged with
  the correlation id, no state change;
- unknown ``externalRef`` → 404 logged;
- redelivery → no-op 200 (the guarded transition finds the instruction already
  ``confirmed``).

**The shared guarded confirmation transaction** (:func:`apply_confirmation`)
is the single confirmation path all three sources converge on (sync response,
signed callback, sweeper poll): the guarded ``sent → confirmed`` transition in
one transaction with the billing-state update (charge-start → ``active`` +
external charge ref + in-flight cleared; charge-stop → ``stopped``, ref
retained), the fallout resolution and **two** outbox rows (instruction state
change + customer-bill state change). A guarded confirmation finding the
instruction already ``confirmed`` is a no-op (the redelivered confirmation —
no second projection change, no second event).

**The shared failure path** (:func:`fail_instruction`) implements §3.5:
attempts < max → backoff, no state change, no event; exhausted → guarded
``failed`` + billing state (charge-start → ``failed``; a **charge-stop**
failure keeps ``active``) + fallout item + instruction event carrying the
reason.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from galaxy_common import db
from galaxy_common.db import Executor
from galaxy_common.events import OutboxRow
from galaxy_common.handler import TmfRequest, TmfResponse, tmf_handler
from galaxy_common.observability import get_correlation, setup_observability
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from billing_bridge import config, deps, domain, events, repository

__all__ = [
    "CALLBACK_HMAC_SECRET_NAME",
    "CONFIRMATION_REPLAY_WINDOW_S",
    "ConfirmationOutcome",
    "apply_confirmation",
    "callback_handler",
    "fail_instruction",
    "verify_callback_signature",
]

_observability = setup_observability()
_logger = _observability.logger
_metrics = _observability.metrics

#: The **receiver** callback HMAC secret (Secrets Manager). Held only by the
#: hub (signs leg 2) and the billing-bridge API function (verifies); the NRM
#: simulator never holds it (TM-IS-01 split — the simulator signs its callback
#: to the hub's receiver with the registry entry's callback secret).
CALLBACK_HMAC_SECRET_NAME = "galaxy/dev/billing-bridge/callback-hmac"

#: The replay window (design §5.4): signatures older than this are rejected.
CONFIRMATION_REPLAY_WINDOW_S = 300.0


@dataclass(frozen=True)
class ConfirmationOutcome:
    """What one confirmation delivery produced:

    - ``applied`` — this delivery applied the confirmation;
    - ``conflict`` — the instruction moved to another state (the caller maps
      it to a 409).
    """

    applied: bool
    instruction_id: str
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
    callback carries a valid, fresh, constant-time-verified signature.

    ``X-Galaxy-Timestamp`` is accepted as **Unix epoch seconds** (the format
    the hub's delivery signs with — integration-hub design §4.4, the platform
    convention the hub's own receiver pins; deploy-2, board m-1063) **or** as
    ISO 8601 (the format this API's contract documents). The signature covers
    the exact header value, so accepting two parse formats does not weaken
    the check; a value that parses as neither is a malformed signature."""
    invalid = TmfApiError(
        TmfErrorKind.AUTHENTICATION,
        reason="InvalidSignature",
        message="Callback signature is missing, malformed or outside the replay window",
    )
    if not signature or not timestamp or raw_body is None:
        raise invalid
    # The timestamp is part of the signed input; parse it for the replay
    # window (a malformed timestamp is a malformed signature).
    signed_at_s: float
    try:
        # The hub's delivery convention: Unix epoch seconds (integer string).
        signed_at_s = int(timestamp)
    except ValueError:
        try:
            # Python 3.11+ parses the trailing "Z" natively.
            signed_at = datetime.fromisoformat(timestamp)
        except ValueError:
            raise invalid from None
        if signed_at.tzinfo is None:
            signed_at = signed_at.replace(tzinfo=UTC)
        signed_at_s = signed_at.timestamp()
    age_s = time.time() - signed_at_s
    if age_s > CONFIRMATION_REPLAY_WINDOW_S or age_s < -CONFIRMATION_REPLAY_WINDOW_S:
        raise invalid
    expected = hmac.new(
        _receiver_secret().encode("utf-8"),
        f"{timestamp}.{raw_body}".encode(),
        hashlib.sha256,
    ).hexdigest()
    # TM-IS-01/T-9: constant-time comparison — never ``==``.
    if not hmac.compare_digest(expected, signature):
        raise invalid


# --------------------------------------------------------------------------
# The shared guarded confirmation transaction (design §3.4)
# --------------------------------------------------------------------------


def apply_confirmation(
    instruction: dict[str, Any],
    *,
    confirmation_id: str,
    correlation_id: str,
    external_ref: str | None = None,
) -> ConfirmationOutcome:
    """Apply one confirmation through the guarded ``sent → confirmed``
    transition. One transaction: the guarded state update, the billing-state
    update (charge-start → ``active`` + ref; charge-stop → ``stopped``, ref
    retained), the open fallout resolution and the two outbox rows.
    ``external_ref`` (the billing system's charge id) is stamped on the
    instruction when given. Post-commit: publish (failure absorbed)."""
    instruction_id = str(instruction["id"])
    kind = str(instruction["kind"])
    confirmed_at = datetime.now(UTC)
    new_state = domain.target_billing_state(kind)
    # The event bodies are built from the committed facts: when the
    # confirmation carries the charge reference and the in-hand row does not,
    # merge it in (the events must carry the charge id).
    event_instruction = instruction
    resolved_ref = external_ref or instruction.get("external_charge_ref")
    if resolved_ref and not instruction.get("external_charge_ref"):
        event_instruction = {**instruction, "external_charge_ref": resolved_ref}

    def work(
        conn: Executor,
    ) -> tuple[ConfirmationOutcome, list[OutboxRow]]:
        applied = repository.confirm_from_sent(
            conn,
            instruction_id,
            confirmation_id=confirmation_id,
            confirmed_at=confirmed_at,
            external_ref=resolved_ref,
        )
        if applied:
            entry = repository.load_state_by_grain(
                conn,
                order_id=str(instruction["order_id"]),
                order_item_id=str(instruction["order_item_id"]),
            )
            previous_state = entry["state"] if entry else "pending"
            if entry is None:
                # Defensive: the accept transaction always creates the entry.
                entry_id = repository.upsert_state_pending(
                    conn,
                    order_id=str(instruction["order_id"]),
                    order_item_id=str(instruction["order_item_id"]),
                    billing_account_id=str(instruction["billing_account_id"]),
                    in_flight_instruction_id=instruction_id,
                    in_flight_instruction_kind=kind,
                    transitioned_at=confirmed_at,
                )
            else:
                entry_id = str(entry["id"])
            repository.confirm_state(
                conn,
                order_id=str(instruction["order_id"]),
                order_item_id=str(instruction["order_item_id"]),
                state=new_state,
                transitioned_at=confirmed_at,
                external_charge_ref=resolved_ref,
            )
            repository.resolve_open_fallout(conn, instruction_id)
            rows = events.write_confirmation_events(
                conn,
                instruction=event_instruction,
                state_entry_id=entry_id,
                previous_state=str(previous_state),
                new_state=new_state,
                confirmed_at=confirmed_at.isoformat(),
                external_charge_ref=resolved_ref,
                correlation_id=correlation_id,
            )
            return ConfirmationOutcome(True, instruction_id), rows

        # The guard lost the race: re-read against the fresh state.
        fresh = repository.load_instruction(conn, instruction_id)
        if fresh is None:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        if fresh["state"] == domain.CONFIRMED:
            # A redelivered confirmation: no-op (no second projection change,
            # no second event — the spec's scenario).
            return ConfirmationOutcome(False, instruction_id), []
        return ConfirmationOutcome(False, instruction_id, conflict=True), []

    outcome, rows = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(rows, provider=deps.get_provider())
    return outcome


def fail_instruction(
    instruction: dict[str, Any], *, last_error: str, correlation_id: str
) -> bool:
    """The shared failure path (design §3.5): attempts < max → backoff, no
    state change, no event (the sweeper's next attempt); exhausted → guarded
    ``failed`` + billing state (charge-start → ``failed``; a charge-stop
    failure keeps ``active``) + fallout item + instruction event carrying the
    reason — one transaction. Returns whether the guarded transition applied
    (False = a lost race — a clean no-op)."""
    instruction_id = str(instruction["id"])
    kind = str(instruction["kind"])
    policy = config.retry_config()
    # The exhaustion check uses the POST-increment count: with max_attempts=5
    # the instruction fails after the 5th failed attempt (the spec's
    # "the retry policy is exhausted").
    attempts = int(instruction["attempts"]) + 1
    now = datetime.now(UTC)

    if attempts < policy.max_attempts:
        # A retry within the policy: the instruction stays in its current
        # state with the bumped attempt count and the backoff deadline.
        # No state change, no event (retries are not transitions).
        def work_retryable(conn: Executor) -> None:
            repository.record_retryable_failure(
                conn,
                instruction_id,
                attempts=attempts,
                confirm_by=now + timedelta(seconds=policy.backoff_for(attempts + 1)),
                last_error=last_error,
                expected_state=str(instruction["state"]),
            )

        db.transaction(work_retryable, provider=deps.get_provider())
        return False

    # Exhausted: guarded → failed + billing state + fallout + event.
    def work(conn: Executor) -> tuple[bool, list[OutboxRow]]:
        applied = repository.mark_failed(
            conn,
            instruction_id,
            last_error=last_error,
            expected_state=str(instruction["state"]),
        )
        if not applied:
            return False, []
        # The billing state's CURRENT state decides the failure target: a
        # charge-start failure → ``failed``; a charge-stop failure keeps the
        # state (``active`` — the charge is still running).
        entry = repository.load_state_by_grain(
            conn,
            order_id=str(instruction["order_id"]),
            order_item_id=str(instruction["order_item_id"]),
        )
        current_state = str(entry["state"]) if entry is not None else "pending"
        failed_state = domain.failure_billing_state(kind, current_state)
        repository.fail_state(
            conn,
            order_id=str(instruction["order_id"]),
            order_item_id=str(instruction["order_item_id"]),
            state=failed_state,
            transitioned_at=now,
        )
        repository.insert_fallout(
            conn,
            instruction_id=instruction_id,
            order_id=str(instruction["order_id"]),
            order_item_id=str(instruction["order_item_id"]),
            system_id=str(instruction.get("system_id") or "unknown"),
            reason=last_error,
        )
        row = events.write_state_change_event(
            conn,
            instruction=instruction,
            state=domain.FAILED,
            correlation_id=correlation_id,
            last_error=last_error,
        )
        return True, [row]

    applied, rows = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(rows, provider=deps.get_provider())
    return applied


def _correlate(
    instructions: list[dict[str, Any]], result_status: str
) -> dict[str, Any] | None:
    """Pick the instruction a callback correlates to (CR-BB-02).

    ``confirmed``: the charge-start semantics — the ``sent`` start (the
    guarded transition applies to it) or the ``confirmed`` start (the
    redelivery no-op); never a charge-stop, so a redelivered start callback
    cannot misconfirm a sent stop that shares the charge ref. ``failed``:
    the in-flight operation — the ``sent`` row (either kind; a charge-stop
    failure keeps the charge active), else the oldest match (the guarded
    transition is the real guard). ``None`` when nothing correlates (404)."""
    if result_status == "confirmed":
        starts = [row for row in instructions if row["kind"] == "charge-start"]
        return next(
            (row for row in starts if row["state"] == domain.SENT), None
        ) or next((row for row in starts if row["state"] == domain.CONFIRMED), None)
    sent = next((row for row in instructions if row["state"] == domain.SENT), None)
    return sent or (instructions[0] if instructions else None)


# --------------------------------------------------------------------------
# The receiver handler (POST /callbacks/billing-bridge)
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

    instructions = db.transaction(
        lambda conn: repository.list_instructions_by_external_ref(conn, external_ref),
        provider=deps.get_provider(),
    )
    if not instructions:
        # Unknown external reference: rejected and logged (404).
        _logger.warning(
            "callback externalRef matches no instruction",
            extra={"external_ref_present": True},
        )
        raise TmfApiError(TmfErrorKind.NOT_FOUND)

    # CR-BB-02: a charge-start and its charge-stop share the charge's
    # external ref, so the correlation is never row order. The callback leg
    # carries charge-start completions (the delivered NRM confirms
    # charge-stops synchronously inline — no stop confirmations arrive by
    # callback): a CONFIRMED callback correlates only to the charge-start
    # (the `sent` start takes the guarded transition, the `confirmed` start
    # is the redelivery no-op) — a sent charge-stop is never confirmed by a
    # start callback. A FAILED callback correlates to the in-flight
    # operation (the `sent` row, either kind — a charge-stop failure keeps
    # the charge active, design §3.5).
    instruction = _correlate(instructions, str(result["status"]))
    if instruction is None:
        _logger.warning(
            "callback externalRef matches no correlatable instruction",
            extra={"external_ref_present": True},
        )
        raise TmfApiError(TmfErrorKind.NOT_FOUND)

    if str(result["status"]) == "confirmed":
        outcome = apply_confirmation(
            instruction,
            confirmation_id=confirmation_id,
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

    # A failed result: classified like an invoke failure (design §3.5 — the
    # retry policy is owned by billing-bridge; the hub's retryable flag is
    # recorded in last_error for operator context).
    error = result.get("error") if isinstance(result.get("error"), dict) else None
    error_dict: dict[str, Any] = dict(error) if error else {}
    code = error_dict.get("code") if isinstance(error_dict.get("code"), str) else None
    message = (
        error_dict.get("message")
        if isinstance(error_dict.get("message"), str)
        else None
    )
    last_error = (
        f"{code}: {message}"
        if code and message
        else (message or code or "billing system reported failure")
    )
    _logger.info(
        "callback reported a failure; the retry policy decides",
        extra={
            "instruction_id": instruction["id"],
            "retryable": domain.classify_error(error_dict or None),
        },
    )
    fail_instruction(instruction, last_error=last_error, correlation_id=correlation_id)
    return TmfResponse(200, {"applied": False, "instructionId": instruction["id"]})


#: The callback route is **HMAC-authenticated, not JWT** (design §5.4): the
#: handler factory's auth requirement is satisfied by ``exempt=True`` (the
#: route is deliberately not JWT-protected — the HMAC verification inside the
#: core is its authentication, code-reviewed against §8.6).
callback_handler = tmf_handler(
    _callback_core,
    handler_name="billingBridge.callback",
    exempt=True,
)
