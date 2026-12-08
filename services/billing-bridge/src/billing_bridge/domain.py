"""The instruction state machine, guarded-transition outcomes, the
error-classification predicate and the billability rule (design §3.1, §3.5,
D12 — tasks 3.1/3.2).

Pure module — no I/O. Every mutation is executed elsewhere as a guarded
atomic ``UPDATE … WHERE id = %s AND state = <expected>`` (repository); this
module owns the **transition map** and the **outcome mapping**:

- ``accepted → sent → confirmed | failed``; ``accepted → cancelled``
  (PONR = dispatch); operator retry ``failed → sent`` re-entry;
- a lost race on a guarded update is a clean no-op (already in the target
  state — the redelivered confirmation) or a 409 (state moved on) — never a
  double projection change or double event;
- the cancel guard: ``sent``/``confirmed``/``failed`` → 409
  ``PastPointOfNoReturn``; ``cancelled`` → no-op 200; post-confirmation
  cancellation is a new charge-stop instruction, never a recall;
- the retry guard: non-``failed`` → 409 ``StateConflict``;
- :func:`classify_error` per §3.5: connection errors, read timeouts, HTTP
  429, 5xx and hub-unavailable are **retryable**; HTTP 4xx (including the
  simulator's reject-scenario vendor 409) is **permanent** — but the spec's
  wording retries rejections within the policy too, so the hub's
  ``retryable`` flag is recorded in ``last_error`` for operator context;
- the billability rule (D12): a product specification is billable iff it
  defines a characteristic named ``GALAXY_BILLABLE_CHARACTERISTIC`` of
  ``boolean`` valueType whose effective value is true.
"""

from __future__ import annotations

import os
from typing import Any, Literal

from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = [
    "ACCEPTED",
    "CANCELLED",
    "CANCEL_PAST_PONR_STATES",
    "CONFIRMED",
    "FAILED",
    "PAST_PONR_MESSAGE",
    "SENT",
    "STATES",
    "billable_characteristic_name",
    "cancel_outcome",
    "classify_error",
    "failure_billing_state",
    "is_billable",
    "is_permanent",
    "retry_outcome",
    "target_billing_state",
]

#: The instruction states (design §3.1).
ACCEPTED = "accepted"
SENT = "sent"
CONFIRMED = "confirmed"
FAILED = "failed"
CANCELLED = "cancelled"

STATES = frozenset({ACCEPTED, SENT, CONFIRMED, FAILED, CANCELLED})

#: The states past the point of no return (PONR = dispatch): cancelling any
#: of them is a 409 ``PastPointOfNoReturn`` — the charge is never recalled.
CANCEL_PAST_PONR_STATES = frozenset({SENT, CONFIRMED, FAILED})

PAST_PONR_MESSAGE = (
    "past the point of no return; the charge is not recalled. If the product "
    "is cancelled after confirmation, submit a charge-stop instruction"
)

#: The instruction kinds (design §3.1).
KINDS = frozenset({"charge-start", "charge-stop"})


# --------------------------------------------------------------------------
# Guarded-transition outcomes (the cancel/retry command mapping)
# --------------------------------------------------------------------------


def cancel_outcome(current_state: str, guarded_applied: bool) -> TmfApiError | None:
    """The cancel command's outcome for an instruction in ``current_state``
    after the guarded ``accepted → cancelled`` update:

    - ``guarded_applied`` → None (the cancellation committed — 200);
    - already ``cancelled`` → None (no-op 200 — the original resource);
    - ``sent``/``confirmed``/``failed`` → 409 ``PastPointOfNoReturn``;
    - anything else → 409 ``StateConflict`` (defensive).
    """
    if guarded_applied or current_state == CANCELLED:
        return None
    if current_state in CANCEL_PAST_PONR_STATES:
        return TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="PastPointOfNoReturn",
            message=(
                f"Instruction is in state '{current_state}' — {PAST_PONR_MESSAGE}"
            ),
        )
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT,
        reason="StateConflict",
        message=f"Instruction is in state '{current_state}'; cannot cancel",
    )


def retry_outcome(current_state: str, guarded_applied: bool) -> TmfApiError | None:
    """The retry command's outcome: only a ``failed`` instruction re-enters
    the lifecycle; a non-``failed`` state is a 409 ``StateConflict`` (the
    instruction is unchanged)."""
    if guarded_applied:
        return None
    if current_state != FAILED:
        return TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=(
                f"Only a 'failed' instruction can be retried; instruction is "
                f"in state '{current_state}'"
            ),
        )
    # failed but the guard lost the race (state moved on): re-read and 409.
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT,
        reason="StateConflict",
        message="Retry lost a state race; re-read the instruction",
    )


# --------------------------------------------------------------------------
# Error classification (design §3.5 — the threat-model §3.5 decision)
# --------------------------------------------------------------------------


def classify_error(error: dict[str, Any] | None) -> bool:
    """The §3.5 predicate on a hub ``ConnectorResult.error`` (or a callback
    ``result.error``): True = **retryable** (bounded re-dispatch with the
    same idempotency key), False = **permanent**.

    Retryable: connection errors, read timeouts, HTTP 429, HTTP 5xx,
    hub-unavailable. Permanent: HTTP 4xx (validation, auth) — including the
    simulator's reject-scenario vendor 409. An error without a status or a
    retryable hint is treated as retryable (the safe direction for
    transient infrastructure failures; a permanent rejection always carries
    its 4xx status). The hub's ``retryable`` flag is recorded in
    ``last_error`` for operator context either way (design Risks).
    """
    if error is None:
        return True
    retryable = error.get("retryable")
    if isinstance(retryable, bool):
        return retryable
    status = error.get("status") or error.get("code")
    if isinstance(status, int):
        if status == 429:
            return True
        return not (400 <= status < 500)
    if isinstance(status, str):
        # A hub code like "hub-unavailable" / "read-timeout" / "connection"
        # is retryable; an HTTP-status-shaped code is classified by band.
        lowered = status.lower()
        if lowered.isdigit():
            code = int(lowered)
            if code == 429:
                return True
            return not (400 <= code < 500)
        return True
    return True


def is_permanent(exc: BaseException) -> bool:
    """The consumer's per-message classification (design §6): a TMF
    400/404/409-class error is a **permanent** rejection (logged + acked —
    retrying cannot help); everything else (503 policy/OCC, unexpected) is
    transient (batch item failure → redelivery → DLQ after 5)."""
    if isinstance(exc, TmfApiError):
        return exc.kind in (
            TmfErrorKind.VALIDATION,
            TmfErrorKind.NOT_FOUND,
            TmfErrorKind.STATE_CONFLICT,
        )
    return False


# --------------------------------------------------------------------------
# Billing-state targets (design §2/§3.4/§3.5)
# --------------------------------------------------------------------------


def target_billing_state(kind: str) -> Literal["active", "stopped"]:
    """The billing state a confirmed instruction produces: charge-start →
    ``active``; charge-stop → ``stopped``."""
    return "stopped" if kind == "charge-stop" else "active"


def failure_billing_state(kind: str, current_state: str) -> str:
    """The billing state a failed instruction leaves (design §3.5): a
    charge-start failure → ``failed``; a **charge-stop** failure keeps the
    current state (``active`` — the charge is still running, the stop
    failed)."""
    if kind == "charge-stop":
        return current_state
    return "failed"


# --------------------------------------------------------------------------
# Billability (design D12)
# --------------------------------------------------------------------------

#: The product-specification characteristic deciding billability (design
#: §12 ``GALAXY_BILLABLE_CHARACTERISTIC``; default ``billable``).
BILLABLE_CHARACTERISTIC_ENV = "GALAXY_BILLABLE_CHARACTERISTIC"
DEFAULT_BILLABLE_CHARACTERISTIC = "billable"


def billable_characteristic_name() -> str:
    """The configured billability characteristic name."""
    return (
        os.environ.get(BILLABLE_CHARACTERISTIC_ENV) or DEFAULT_BILLABLE_CHARACTERISTIC
    )


def is_billable(spec: dict[str, Any], characteristic_name: str) -> bool:
    """The billability evaluation rule (D12).

    A product specification is **billable** iff it defines a characteristic
    named ``characteristic_name`` of ``boolean`` valueType whose effective
    value is true:

    - the characteristic is **absent** → not billable;
    - the characteristic exists with ``valueType: boolean`` and no
      single-valued constraint → **billable** (existence implies billable);
    - ``constraints.allowedValues`` with **exactly one** entry constrains the
      effective value to that entry (``allowedValues: [false]`` → not
      billable; ``allowedValues: [true]`` → billable);
    - a non-boolean valueType → not billable (the rule requires boolean).
    """
    characteristics = spec.get("characteristics")
    if not isinstance(characteristics, list):
        return False
    for characteristic in characteristics:
        if not isinstance(characteristic, dict):
            continue
        if characteristic.get("name") != characteristic_name:
            continue
        if characteristic.get("valueType") != "boolean":
            return False
        constraints = characteristic.get("constraints")
        allowed = (
            constraints.get("allowedValues") if isinstance(constraints, dict) else None
        )
        if isinstance(allowed, list) and len(allowed) == 1:
            return bool(allowed[0])
        return True
    return False
