"""The adopt-existing bulk-load module (add-installed-base-read-and-adopt —
design D7–D11, tasks 3.2–3.5 + the adoption API handlers of 4.2).

**No durable execution — deliberately (extends ADR-0012; design D9).** The
adoption lifecycle runs as plain Lambdas plus the delivered reconciliation
sweeper: no ``@durable_execution``, no ``wait_for_callback``. The state lives
entirely in DSQL; every writer is idempotent under the guarded transitions.

**Accept (one idempotent module, both entries).** Mirrors the delivered
``accept.py`` algorithm: closed-payload validation (structural faults reject
the whole request — no batch; per-entry *content* faults resolve as that
entry's ``rejected`` result — the batch continues) → per-entry assignment
resolution at accept time (unassigned type → entry ``rejected`` naming the
type) → one DSQL transaction (batch ``accepted`` + entries + counts +
``OutboxWriter(InventoryAdoptionStateChangeEvent, accepted)``) → post-commit
publish → the post-accept rollup pass (every entry ``rejected`` → guarded
batch ``failed``; otherwise ``accepted → inProgress`` — the dispatch gate) →
the inline chunked dispatch (bounded by the invocation budget; undispatched
entries stay ``pending`` for the sweeper). A ``UNIQUE(idempotency_key)``
violation rolls back, loads the original and returns the original 201-shaped
result.

**Per-entry outcome transitions** (the delivered ``apply_dispatch_result``
pattern on the same per-type apply operation/payload shape — D2 ruling, board
m-2474 — with the adoption stamps): ``completed`` → guarded ``pending →
dispatched → adopted``
in one transaction (projection row, per-type state event with the batch
reference, rollup); ``accepted`` → ``dispatched`` + external ref + deadline +
the batch ``dispatched_at`` PONR stamp (first time only); retryable failure →
attempts + 1 + jittered backoff (the delivered policy reused verbatim);
permanent failure → guarded ``failed`` + fallout item + rollup.

**Confirmation paths** converge on one guarded transition
(:func:`apply_adoption_confirmation`): the sync response, the signed-callback
adoption branch and the sweeper's poll fallback. A confirmation landing on a
**cancelled** batch takes the divergence record (log + metric + fallout item —
never applied, never dropped; the delivered TM-IS-02 pattern).

**Cancel vs PONR / operator retry:** cancel is a guarded ``accepted →
cancelled`` (no call to any source of truth); after the first dispatch it is
409 ``PastPointOfNoReturn``. Retry re-enters the ``failed`` entries with the
**same per-entry key** and the batch back to ``inProgress``.
"""

from __future__ import annotations

import random
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import psycopg
from galaxy_common import (
    IdempotencySpec,
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    db,
    tmf_handler,
)
from galaxy_common.db import Executor
from galaxy_common.events import OutboxRow
from galaxy_common.observability import get_correlation, setup_observability
from galaxy_common.policy import authorize
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from inventory_sync import (
    accept,
    config,
    deps,
    domain,
    events,
    installed_base,
    repository,
)
from inventory_sync.config import API_BASE_PATH, auth_config
from inventory_sync.hub_adapter import (
    ConnectorError,
    ConnectorResult,
    UnknownInventoryTypeError,
    apply_operation,
)

__all__ = [
    "MANAGE_ACTION",
    "SUBMIT_ACTION",
    "VIEW_ACTION",
    "AdoptionAcceptResult",
    "AdoptionConfirmationOutcome",
    "accept_adoption_async",
    "apply_adoption_confirmation",
    "batch_to_resource",
    "cancel_adoption_batch_cmd",
    "create_handler",
    "entry_to_resource",
    "retry_adoption_batch_cmd",
    "rollup_adoption_batch_state",
]

_observability = setup_observability()
_logger = _observability.logger
_metrics = _observability.metrics

#: The adoption commands' Cedar actions (design D12 / LLD Security).
SUBMIT_ACTION = "submitAdoptionBatch"
MANAGE_ACTION = "manageAdoptionBatch"
VIEW_ACTION = "viewAdoptionBatch"
BATCH_RESOURCE = "AdoptionBatch"
ENTRY_RESOURCE = "AdoptionEntry"

#: The divergence fallout reason (the delivered TM-IS-02 pattern, adoption
#: variant): the source of truth applied an entry while the batch was
#: cancelled.
ADOPTION_DIVERGENCE_REASON = "sot-applied-adoption-entry-cancelled"

#: The dispatch budget guard: the inline loop stops when the remaining
#: invocation budget drops below ``GALAXY_HUB_TIMEOUT_S`` + margin (REV-IS-4
#: posture — the API function is 30 s, the consumer 60 s). The function budget
#: is an env-tunable constant (the stack sets it per function); undispatched
#: entries stay ``pending`` and the sweeper picks them up within one interval.
_FUNCTION_BUDGET_ENV = "GALAXY_INVENTORY_FUNCTION_BUDGET_S"
DEFAULT_FUNCTION_BUDGET_S = 25.0
_BUDGET_MARGIN_S = 2.0


# --------------------------------------------------------------------------
# Closed Pydantic create models (contract › AdoptionBatchCreate /
# AdoptionEntryCreate; TM-18 carry-forward — ``extra="forbid"``)
# --------------------------------------------------------------------------


class AdoptionEntryCreate(BaseModel):
    """One existing inventory entry to adopt (contract › AdoptionEntryCreate
    — closed: an unknown key is rejected with a TMF 400)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    type: str | None = Field(default=None, alias="@type")
    inventoryType: Literal["product", "service", "resource"]
    customerId: str = Field(min_length=1)
    siteId: str | None = Field(default=None, min_length=1)
    inventoryItemId: str | None = Field(default=None, min_length=1)
    inventory: dict[str, Any]


class AdoptionBatchCreate(BaseModel):
    """The closed create payload (contract › AdoptionBatchCreate — closed
    against ``{@type, entries}``)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    type: str | None = Field(default=None, alias="@type")
    entries: list[AdoptionEntryCreate] = Field(min_length=1)


# --------------------------------------------------------------------------
# The accept result + confirmation outcome
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class AdoptionAcceptResult:
    """What one accept run produced: the 201-shaped response and the outcome
    the consumer logs (``accepted`` | ``duplicate-key``)."""

    response: TmfResponse
    outcome: str
    batch_id: str


@dataclass(frozen=True)
class AdoptionConfirmationOutcome:
    """What one confirmation delivery produced:

    - ``applied`` — this delivery applied the confirmation;
    - ``divergence`` — the batch was ``cancelled`` while the source of truth
      had applied the entry (recorded, never dropped silently);
    - ``conflict`` — the entry moved to another state (the caller maps it to
      a 409).
    """

    applied: bool
    entry_id: str
    divergence: bool = False
    conflict: bool = False


# --------------------------------------------------------------------------
# The resource projections (contract › AdoptionBatch / AdoptionEntry)
# --------------------------------------------------------------------------


def batch_to_resource(batch: dict[str, Any]) -> dict[str, Any]:
    """The ``AdoptionBatch`` TMF630 resource as returned by every batch route
    (contract › AdoptionBatch)."""
    resource: dict[str, Any] = {
        "id": batch["id"],
        "href": f"{API_BASE_PATH}/adoptionBatch/{batch['id']}",
        "@type": "AdoptionBatch",
        "state": batch["state"],
        "entryCount": batch["entry_count"],
        "adoptedCount": batch["adopted_count"],
        "rejectedCount": batch["rejected_count"],
        "failedCount": batch["failed_count"],
        "createdAt": batch.get("created_at"),
        "updatedAt": batch.get("updated_at"),
    }
    if batch.get("dispatched_at"):
        resource["dispatchedAt"] = batch["dispatched_at"]
    if batch.get("cancelled_at"):
        resource["cancelledAt"] = batch["cancelled_at"]
    return resource


def entry_to_resource(entry: dict[str, Any]) -> dict[str, Any]:
    """The ``AdoptionEntry`` TMF630 resource (contract › AdoptionEntry —
    ``result`` is the entry's state)."""
    resource: dict[str, Any] = {
        "id": entry["id"],
        "href": f"{API_BASE_PATH}/adoptionEntry/{entry['id']}",
        "@type": "AdoptionEntry",
        "batchId": entry["batch_id"],
        "entryIndex": entry["entry_index"],
        "inventoryType": entry["inventory_type"],
        "customerId": entry["customer_id"],
        "result": entry["state"],
        "attempts": entry["attempts"],
        "createdAt": entry.get("created_at"),
        "updatedAt": entry.get("updated_at"),
    }
    optional = {
        "siteId": entry.get("site_id"),
        "inventoryItemId": entry.get("inventory_item_id"),
        "externalRef": entry.get("external_ref"),
        "lastError": entry.get("last_error"),
        "dispatchedAt": entry.get("dispatched_at"),
        "confirmedAt": entry.get("confirmed_at"),
    }
    for key, value in optional.items():
        if value is not None:
            resource[key] = value
    return resource


# --------------------------------------------------------------------------
# The outbound adoption body (design › Integration — the adoption stamps)
# --------------------------------------------------------------------------


def _adoption_characteristics(
    inventory: dict[str, Any], key: str, *, customer_id: str, batch_id: str
) -> list[dict[str, Any]]:
    """The caller's characteristics plus the adoption stamps
    ``galaxyCustomerId`` + ``galaxyAdoptionBatchId`` (replacing the order
    references the instruction dispatch stamps)."""
    chars = inventory.get(key)
    characteristics = (
        [dict(char) for char in chars if isinstance(char, dict)]
        if isinstance(chars, list)
        else []
    )
    return [
        *characteristics,
        {"name": "galaxyCustomerId", "valueType": "string", "value": customer_id},
        {
            "name": "galaxyAdoptionBatchId",
            "valueType": "string",
            "value": batch_id,
        },
    ]


def build_adoption_body(entry: dict[str, Any], *, now_iso: str) -> dict[str, Any]:
    """The outbound TMF637/638/639 create body for one adoption entry — the
    delivered ``build_{type}_body`` shape with the order-reference stamps
    replaced by the adoption stamps; ``inventoryItemId`` present → the body
    carries the item ``id`` (the create-or-update surface adopts/updates it);
    ``state``/``status`` ``active``."""
    payload = entry.get("payload") or {}
    inventory = payload.get("inventory") or {}
    inventory_type = str(entry["inventory_type"])
    customer_id = str(entry["customer_id"])
    batch_id = str(entry["batch_id"])
    body: dict[str, Any] = {}
    if inventory_type == "product":
        body = {
            "@type": "Product",
            "status": "active",
            "productSpecification": inventory.get("productSpecification") or {"id": ""},
            "productCharacteristic": _adoption_characteristics(
                inventory,
                "productCharacteristic",
                customer_id=customer_id,
                batch_id=batch_id,
            ),
            "startDate": now_iso,
        }
    elif inventory_type == "service":
        body = {
            "@type": "Service",
            "state": "active",
            "serviceSpecification": inventory.get("serviceSpecification") or {"id": ""},
            "serviceCharacteristic": _adoption_characteristics(
                inventory,
                "serviceCharacteristic",
                customer_id=customer_id,
                batch_id=batch_id,
            ),
            "startDate": now_iso,
        }
    else:
        body = {
            "@type": "Resource",
            "administrativeState": "unlocked",
            "operationalState": "enable",
            "usageState": "active",
            "resourceSpecification": inventory.get("resourceSpecification")
            or {"id": ""},
            "resourceCharacteristic": _adoption_characteristics(
                inventory,
                "resourceCharacteristic",
                customer_id=customer_id,
                batch_id=batch_id,
            ),
            "startOperatingDate": now_iso,
        }
    if entry.get("inventory_item_id"):
        body["id"] = entry["inventory_item_id"]
    if entry.get("site_id"):
        if inventory_type == "resource":
            body["place"] = {"id": entry["site_id"], "role": "install"}
        else:
            body["place"] = [{"id": entry["site_id"], "role": "install"}]
    return body


# --------------------------------------------------------------------------
# The guarded rollup (design › Adoption lifecycle — the only writer of the
# batch state besides the accept/cancel/retry guards)
# --------------------------------------------------------------------------

#: The batch states the rollup re-evaluates. ``accepted`` is included for the
#: post-accept pass (every entry ``rejected`` → the batch goes straight to
#: ``failed`` — no dispatch); ``partial`` is re-evaluable: the last failed
#: entry adopting after an operator retry moves it to ``completed``.
#: ``cancelled``/``completed``/``failed`` are terminal for the rollup (a
#: retried batch re-enters ``inProgress`` first).
_ROLLUP_REEVALUABLE_STATES = frozenset({"accepted", "inProgress", "partial"})


def _rollup_target(
    batch: dict[str, Any],
    *,
    adopted: int,
    rejected: int,
    failed: int,
    unresolved: int,
) -> str | None:
    """The pure rollup target computation (design › Adoption lifecycle):

    - a batch with **unresolved** entries (``pending``/``dispatched``) is
      still in progress — no-op (the design's "else: return no-op — still in
      progress");
    - all entries adopted → ``completed``;
    - adopted > 0 and (rejected + failed) > 0 → ``partial``;
    - adopted == 0 and (rejected + failed) > 0 → ``failed``;
    - the target equal to the current state → no-op (exactly one event per
      committed transition — a re-rollup of an already-rolled-up batch emits
      nothing).
    """
    if unresolved > 0:
        return None
    total = batch["entry_count"]
    if total > 0 and adopted == total:
        target = "completed"
    elif adopted > 0 and (rejected + failed) > 0:
        target = "partial"
    elif adopted == 0 and (rejected + failed) > 0:
        target = "failed"
    else:
        return None
    if target == batch["state"]:
        return None
    return target


def _rollup_counts(conn: Executor, batch_id: str) -> tuple[int, int, int, int]:
    """The fresh entry-state counts (the rollup recomputes from **fresh**
    states on every attempt — a lost race is a clean no-op)."""
    adopted = repository.count_adoption_entries(conn, batch_id, state="adopted")
    rejected = repository.count_adoption_entries(conn, batch_id, state="rejected")
    failed = repository.count_adoption_entries(conn, batch_id, state="failed")
    unresolved = repository.count_adoption_entries(conn, batch_id, state="pending") + (
        repository.count_adoption_entries(conn, batch_id, state="dispatched")
    )
    return adopted, rejected, failed, unresolved


def promote_accepted_batch(
    batch_id: str,
    *,
    fallback_batch: dict[str, Any] | None,
    correlation_id: str,
) -> bool:
    """The guarded ``accepted → inProgress`` promotion (+ its event) — the
    dispatch gate. One transaction; False on a lost race (a concurrent cancel,
    or the sweeper's recovery leg already promoted). Shared by the accept
    path and the sweeper's stuck-``accepted`` recovery (RC-IB-4): a batch
    whose gate transaction failed here would otherwise stay ``accepted``
    forever — both sweeper scans require ``inProgress``.

    ``fallback_batch`` is the caller's just-read batch dict (the event writer
    needs a batch row even if the re-read inside the transaction comes up
    empty — it cannot, but the guard is cheap)."""

    def gate(conn: Executor) -> tuple[bool, list[OutboxRow]]:
        applied = repository.mark_adoption_batch_in_progress(conn, batch_id)
        if not applied:
            return False, []
        fresh = repository.load_adoption_batch(conn, batch_id) or fallback_batch
        if fresh is None:
            return False, []
        row = events.write_adoption_state_event(
            conn, batch=fresh, state="inProgress", correlation_id=correlation_id
        )
        return True, [row]

    applied, rows = db.transaction(gate, provider=deps.get_provider())
    events.publish_rows(rows, provider=deps.get_provider())
    return applied


def rollup_adoption_batch_state(batch_id: str, *, correlation_id: str) -> bool:
    """The guarded rollup: recompute the counts from **fresh** entry states,
    compute the target state, guarded ``UPDATE … WHERE id AND state`` + the
    outbox row in the same transaction. A lost race is a clean no-op (the
    py-common bounded jittered OCC retry recomputes on retry). Returns whether
    a transition committed."""

    def work(conn: Executor) -> tuple[bool, list[OutboxRow]]:
        batch = repository.load_adoption_batch(conn, batch_id)
        if batch is None or batch["state"] not in _ROLLUP_REEVALUABLE_STATES:
            return False, []  # terminal or cancelled — no-op
        adopted, rejected, failed, unresolved = _rollup_counts(conn, batch_id)
        target = _rollup_target(
            batch,
            adopted=adopted,
            rejected=rejected,
            failed=failed,
            unresolved=unresolved,
        )
        if target is None:
            return False, []  # still in progress — no-op
        applied = repository.rollup_adoption_batch(
            conn,
            batch_id,
            target_state=target,
            adopted_count=adopted,
            rejected_count=rejected,
            failed_count=failed,
            expected_state=batch["state"],
        )
        if not applied:
            return False, []
        event_batch = {
            **batch,
            "state": target,
            "adopted_count": adopted,
            "rejected_count": rejected,
            "failed_count": failed,
        }
        row = events.write_adoption_state_event(
            conn, batch=event_batch, state=target, correlation_id=correlation_id
        )
        return True, [row]

    applied, rows = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(rows, provider=deps.get_provider())
    return applied


# --------------------------------------------------------------------------
# The shared guarded confirmation transition (design › Adoption lifecycle)
# --------------------------------------------------------------------------


def apply_adoption_confirmation(
    entry: dict[str, Any],
    *,
    confirmation_id: str,
    correlation_id: str,
    external_ref: str | None = None,
) -> AdoptionConfirmationOutcome:
    """Apply one confirmation through the guarded transition — the single
    path all three confirmation sources converge on (sync response, signed
    callback, sweeper poll).

    The guard is the **fresh DB state** read inside the transaction (an
    ``adopted`` entry is a no-op; a ``pending`` one runs the guarded
    ``pending → dispatched → adopted`` inline; anything else conflicts) —
    the caller's view of the state is never trusted (RC-IB-5: the former
    ``guard_state`` parameter was dead). One transaction: the guarded state
    updates, the adoption-grain projection row, the open-fallout resolution,
    the per-type state event with the batch reference and the batch rollup. A
    confirmation landing on a **cancelled** batch takes the divergence record
    (log + metric + fallout item — D10); a redelivered confirmation (entry
    already ``adopted``) is a no-op."""
    entry_id = str(entry["id"])
    batch_id = str(entry["batch_id"])
    confirmed_at = datetime.now(UTC)
    confirmed_at_iso = confirmed_at.isoformat()

    def work(conn: Executor) -> tuple[AdoptionConfirmationOutcome, list[OutboxRow]]:
        batch = repository.load_adoption_batch(conn, batch_id)
        if batch is None:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        if batch["state"] == "cancelled":
            # The cancel-vs-dispatch race (D10): the source of truth applied
            # the entry while the batch was cancelled — recorded, never
            # applied, never silently dropped.
            repository.insert_fallout(
                conn,
                update_id=None,
                order_id=None,
                order_item_id=None,
                system_id=str(entry.get("assigned_system_id") or ""),
                reason=ADOPTION_DIVERGENCE_REASON,
                adoption_entry_id=entry_id,
                batch_id=batch_id,
            )
            return AdoptionConfirmationOutcome(False, entry_id, divergence=True), []

        fresh = repository.load_adoption_entry(conn, entry_id)
        if fresh is None:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        if fresh["state"] == "adopted":
            # A redelivered confirmation: no-op (confirmation-id idempotency —
            # no second projection write, no second event).
            return AdoptionConfirmationOutcome(False, entry_id), []
        if fresh["state"] not in ("pending", "dispatched"):
            return (
                AdoptionConfirmationOutcome(False, entry_id, conflict=True),
                [],
            )

        # The inline path (guard ``pending``) establishes the dispatch first:
        # guarded pending → dispatched → adopted in one transaction.
        if fresh["state"] == "pending":
            dispatched = repository.mark_adoption_entry_dispatched(
                conn,
                entry_id,
                external_ref=external_ref or confirmation_id,
                dispatched_at=confirmed_at,
                confirm_by=confirmed_at,
                attempts=int(fresh["attempts"]) + 1,
                expected_state="pending",
            )
            if not dispatched:
                return AdoptionConfirmationOutcome(False, entry_id, conflict=True), []
            repository.stamp_adoption_batch_dispatched(
                conn, batch_id, dispatched_at=confirmed_at
            )

        adopted = repository.mark_adoption_entry_adopted(
            conn,
            entry_id,
            confirmation_id=confirmation_id,
            confirmed_at=confirmed_at,
            external_ref=external_ref,
            expected_state="dispatched",
        )
        if not adopted:
            return AdoptionConfirmationOutcome(False, entry_id, conflict=True), []

        # The adoption-grain projection row (design D13) + the per-type state
        # event with the batch reference + the fallout resolution.
        projection_entry_id = repository.insert_adoption_projection(
            conn,
            inventory_type=str(fresh["inventory_type"]),
            site_id=str(fresh.get("site_id") or ""),
            adoption_batch_id=batch_id,
            adoption_entry_id=entry_id,
            state="active",
            last_confirmed_at=confirmed_at,
        )
        repository.resolve_open_fallout_for_entry(conn, entry_id)
        committed_entry = repository.load_adoption_entry(conn, entry_id) or fresh
        rows = [
            events.write_adoption_confirmation_event(
                conn,
                entry=committed_entry,
                projection_entry_id=projection_entry_id,
                confirmed_at=confirmed_at_iso,
                correlation_id=correlation_id,
            )
        ]
        # The batch rollup in the SAME transaction (exactly one event per
        # committed transition).
        rolled, rollup_rows = _rollup_in_transaction(conn, batch_id, correlation_id)
        rows.extend(rollup_rows)
        del rolled
        return AdoptionConfirmationOutcome(True, entry_id), rows

    outcome, rows = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(rows, provider=deps.get_provider())
    if outcome.divergence:
        _logger.error(
            "source of truth applied an adoption entry for a cancelled batch",
            extra={
                "adoption_entry_id": entry_id,
                "batch_id": batch_id,
                "system_id": entry.get("assigned_system_id"),
                "reason": ADOPTION_DIVERGENCE_REASON,
            },
        )
        _metrics.add_metric("InventorySyncDivergence", "Count", 1)
    return outcome


def _rollup_in_transaction(
    conn: Executor, batch_id: str, correlation_id: str
) -> tuple[bool, list[OutboxRow]]:
    """The rollup inside an existing transaction (the confirmation path and
    the failure path call it before committing) — the same guarded algorithm
    as :func:`rollup_adoption_batch_state`, minus the transaction wrapper."""
    batch = repository.load_adoption_batch(conn, batch_id)
    if batch is None or batch["state"] not in _ROLLUP_REEVALUABLE_STATES:
        return False, []
    adopted, rejected, failed, unresolved = _rollup_counts(conn, batch_id)
    target = _rollup_target(
        batch, adopted=adopted, rejected=rejected, failed=failed, unresolved=unresolved
    )
    if target is None:
        return False, []
    applied = repository.rollup_adoption_batch(
        conn,
        batch_id,
        target_state=target,
        adopted_count=adopted,
        rejected_count=rejected,
        failed_count=failed,
        expected_state=batch["state"],
    )
    if not applied:
        return False, []
    event_batch = {
        **batch,
        "state": target,
        "adopted_count": adopted,
        "rejected_count": rejected,
        "failed_count": failed,
    }
    row = events.write_adoption_state_event(
        conn, batch=event_batch, state=target, correlation_id=correlation_id
    )
    return True, [row]


# --------------------------------------------------------------------------
# The per-entry dispatch + outcome transitions (design › Adoption lifecycle)
# --------------------------------------------------------------------------


def dispatch_adoption_entry(
    entry: dict[str, Any], *, correlation_id: str
) -> ConnectorResult:
    """One dispatch attempt through the hub seam: the adoption body is built
    here and sent with the entry's per-entry idempotency key
    (``<batchId>#e<index>`` — stable across resubmission, sweeper re-dispatch
    and operator retry) to the entry's assigned system (stamped at accept —
    a later assignment switch does not redirect an in-flight entry). The
    apply operation is selected by the entry's ``inventory_type`` (D2 ruling
    — per-type operations; a type with no declared operation is a
    non-retryable configuration error)."""
    try:
        operation = apply_operation(str(entry["inventory_type"]))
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
    body = build_adoption_body(entry, now_iso=now_iso)
    seam = deps.get_hub_seam()
    return seam.invoke(
        system_id=str(entry["assigned_system_id"]),
        operation=operation,
        payload=body,
        idempotency_key=str(entry["idempotency_key"]),
        correlation_id=correlation_id,
    )


def _backoff_seconds(policy: config.RetryConfig, attempts: int) -> float:
    """The jittered (±20%) backoff for the given attempt count (the delivered
    policy reused verbatim — no new knobs)."""
    ceiling = policy.backoff_for(attempts)
    return ceiling * random.uniform(0.8, 1.2)


def mark_adoption_entry_failed_path(
    entry: dict[str, Any], *, last_error: str, correlation_id: str
) -> bool:
    """The shared permanent-failure path: guarded ``→ failed`` + fallout item
    (entry, batch, system, reason; ``last_error`` never the target's body) +
    the batch rollup — one transaction. Returns whether the guarded transition
    applied (False = a lost race — a clean no-op)."""
    entry_id = str(entry["id"])
    batch_id = str(entry["batch_id"])
    now = datetime.now(UTC)

    def work(conn: Executor) -> tuple[bool, list[OutboxRow]]:
        applied = repository.mark_adoption_entry_failed(
            conn,
            entry_id,
            last_error=last_error,
            expected_state=str(entry["state"]),
        )
        if not applied:
            return False, []
        repository.insert_fallout(
            conn,
            update_id=None,
            order_id=None,
            order_item_id=None,
            system_id=str(entry.get("assigned_system_id") or ""),
            reason=last_error,
            adoption_entry_id=entry_id,
            batch_id=batch_id,
        )
        repository.stamp_adoption_batch_dispatched(conn, batch_id, dispatched_at=now)
        rolled, rollup_rows = _rollup_in_transaction(conn, batch_id, correlation_id)
        del rolled
        return True, rollup_rows

    applied, rows = db.transaction(work, provider=deps.get_provider())
    events.publish_rows(rows, provider=deps.get_provider())
    return applied


def apply_entry_dispatch_result(
    entry: dict[str, Any], result: ConnectorResult, *, correlation_id: str
) -> str:
    """Apply one dispatch outcome to the entry (the shared path used by the
    accept inline dispatch, the operator retry and the sweeper's re-dispatch).
    Returns the resulting state label for the caller's log."""
    policy = config.retry_config()
    now = datetime.now(UTC)
    entry_id = str(entry["id"])
    batch_id = str(entry["batch_id"])

    if result.status == "completed":
        data = result.data or {}
        confirmation_id = str(
            data.get("confirmationId") or result.external_ref or f"inline-{entry_id}"
        )
        outcome = apply_adoption_confirmation(
            entry,
            confirmation_id=confirmation_id,
            correlation_id=correlation_id,
            external_ref=result.external_ref,
        )
        return "adopted" if outcome.applied else "adopted-noop"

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
            attempts = int(entry["attempts"]) + 1

            def work(conn: Executor) -> bool:
                applied = repository.mark_adoption_entry_dispatched(
                    conn,
                    entry_id,
                    external_ref=external_ref,
                    dispatched_at=now,
                    confirm_by=now + timedelta(seconds=policy.confirmation_timeout_s),
                    attempts=attempts,
                    expected_state=str(entry["state"]),
                )
                if applied:
                    # The PONR moment: the batch's dispatched_at is stamped
                    # here, first time only.
                    repository.stamp_adoption_batch_dispatched(
                        conn, batch_id, dispatched_at=now
                    )
                return applied

            db.transaction(work, provider=deps.get_provider())
            return "dispatched"

    # failed — classify per the delivered §3.5 predicate (reused verbatim).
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
        attempts = int(entry["attempts"]) + 1
        confirm_by = now + timedelta(seconds=_backoff_seconds(policy, attempts))

        def work_retryable(conn: Executor) -> None:
            repository.record_adoption_entry_retryable_failure(
                conn,
                entry_id,
                attempts=attempts,
                confirm_by=confirm_by,
                last_error=last_error,
                expected_state=str(entry["state"]),
            )

        db.transaction(work_retryable, provider=deps.get_provider())
        return str(entry["state"])  # stays pending — the sweeper retries

    mark_adoption_entry_failed_path(
        entry, last_error=last_error, correlation_id=correlation_id
    )
    return "failed"


# --------------------------------------------------------------------------
# The inline chunked dispatch loop (design › Adoption lifecycle)
# --------------------------------------------------------------------------


def _budget_deadline_monotonic() -> float:
    """The monotonic deadline the inline loop stops at: the function budget
    minus the hub read timeout plus the margin (REV-IS-4 posture)."""
    import os

    raw = os.environ.get(_FUNCTION_BUDGET_ENV, "")
    try:
        budget = float(raw) if raw else DEFAULT_FUNCTION_BUDGET_S
    except ValueError:
        budget = DEFAULT_FUNCTION_BUDGET_S
    from inventory_sync.hub_adapter import DEFAULT_HUB_TIMEOUT_S, HUB_TIMEOUT_ENV

    raw_timeout = os.environ.get(HUB_TIMEOUT_ENV, "")
    try:
        timeout = float(raw_timeout) if raw_timeout else DEFAULT_HUB_TIMEOUT_S
    except ValueError:
        timeout = DEFAULT_HUB_TIMEOUT_S
    return max(0.0, budget - timeout - _BUDGET_MARGIN_S)


def dispatch_pending_entries(
    batch_id: str,
    *,
    correlation_id: str,
    entry_ids: list[str] | None = None,
    started_monotonic: float | None = None,
    deadline_monotonic: float | None = None,
) -> int:
    """The inline chunked dispatch: entries are dispatched **sequentially**
    within the invocation in chunks of ``GALAXY_INVENTORY_ADOPTION_CHUNK``
    (default 10); the loop stops when the batch leaves ``inProgress`` (the
    per-chunk cancel-vs-dispatch re-check) or the budget deadline passes —
    undispatched entries stay ``pending`` for the sweeper. ``entry_ids``
    restricts the loop to specific entries (the operator retry re-dispatches
    exactly the requeued ``failed`` entries). Returns how many entries were
    attempted."""
    chunk = config.adoption_chunk()
    start = started_monotonic if started_monotonic is not None else time.monotonic()
    deadline = (
        deadline_monotonic
        if deadline_monotonic is not None
        else start + _budget_deadline_monotonic()
    )
    attempted = 0
    tried: set[str] = set()
    while True:

        def work(conn: Executor) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
            batch = repository.load_adoption_batch(conn, batch_id)
            if batch is None or batch["state"] != "inProgress":
                return None, []
            if entry_ids is not None:
                entries = []
                for entry_id in entry_ids:
                    entry = repository.load_adoption_entry(conn, entry_id)
                    if entry is not None and entry["state"] in (
                        "pending",
                        "dispatched",
                    ):
                        entries.append(entry)
            else:
                entries = [
                    entry
                    for entry in repository.list_adoption_entries_for_batch(
                        conn, batch_id
                    )
                    if entry["state"] == "pending"
                ]
            return batch, entries

        batch, entries = db.transaction(work, provider=deps.get_provider())
        if batch is None:
            break  # cancelled (the per-chunk re-check) or gone
        pending = [entry for entry in entries if entry["id"] not in tried]
        if not pending:
            break
        if time.monotonic() >= deadline:
            break  # the budget guard — the sweeper picks the rest up
        for entry in pending[:chunk]:
            tried.add(entry["id"])
            try:
                result = dispatch_adoption_entry(entry, correlation_id=correlation_id)
            except Exception as exc:  # noqa: BLE001 — a seam failure is a
                # retryable dispatch failure (the sweeper re-dispatches).
                result = ConnectorResult(
                    status="failed",
                    external_ref=None,
                    data=None,
                    error=ConnectorError(
                        retryable=True,
                        code="seam-error",
                        message=f"hub seam call failed: {type(exc).__name__}",
                    ),
                )
            apply_entry_dispatch_result(entry, result, correlation_id=correlation_id)
            attempted += 1
            if time.monotonic() >= deadline:
                break
    return attempted


# --------------------------------------------------------------------------
# The accept core (design › Adoption lifecycle — steps 1–6)
# --------------------------------------------------------------------------


def _adoption_validation_error(exc: ValidationError) -> TmfApiError:
    """Convert a Pydantic ValidationError to a TMF 400 naming the offender
    with the **full** field path (the contract names the offending key —
    ``entries.0.state``, not just ``entries``)."""
    errors = exc.errors()
    if errors:
        first = errors[0]
        loc = tuple(str(part) for part in first.get("loc", ()))
        error_type = str(first.get("type", ""))
        if error_type == "extra_forbidden" and loc:
            return TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"Unknown field '{'.'.join(loc)}' is not allowed",
            )
        field = ".".join(loc) if loc else "body"
        message = str(first.get("msg", "invalid value"))
        return TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"Invalid value for '{field}': {message}",
        )
    return TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")


def _validate_entry_content(
    entry: AdoptionEntryCreate,
) -> str | None:
    """The per-entry **content** validation (a fault does NOT fail the
    request — it resolves as the entry's ``rejected`` result with the reason):
    the ``inventory`` member must match ``inventoryType`` (the ``@type``
    discriminator) and validate against the type's closed input model (the
    delivered ``_validate_inventory_reference`` checks, reused)."""
    expected = accept._INPUT_TYPES[entry.inventoryType]
    actual = entry.inventory.get("@type")
    if actual != expected:
        return (
            f"inventory '@type' '{actual}' does not match inventoryType "
            f"'{entry.inventoryType}' (expected '{expected}')"
        )
    model: type[
        accept.ProductInventoryInput
        | accept.ServiceInventoryInput
        | accept.ResourceInventoryInput
    ]
    if entry.inventoryType == "product":
        model = accept.ProductInventoryInput
    elif entry.inventoryType == "service":
        model = accept.ServiceInventoryInput
    else:
        model = accept.ResourceInventoryInput
    try:
        model.model_validate(entry.inventory)
    except ValidationError as exc:
        errors = exc.errors()
        if errors:
            loc = ".".join(str(part) for part in errors[0].get("loc", ()))
            return f"inventory.{loc}: {errors[0].get('msg', 'invalid value')}"
        return "inventory is invalid"
    return None


def _resolve_assignment_cached(
    inventory_type: str, cache: dict[str, str | None]
) -> str | None:
    """The type's assigned registry entry, resolved **once per call** (the
    per-entry assignment resolution at accept time); ``None`` when unassigned
    (the entry is then ``rejected`` naming the type — the batch continues,
    D7's partial-success semantics)."""
    if inventory_type not in cache:
        cache[inventory_type] = installed_base.resolve_assignment_or_none(
            inventory_type
        )
    return cache[inventory_type]


def _accept_adoption(
    body_dict: dict[str, Any],
    *,
    idempotency_key: str,
    correlation_id: str,
) -> AdoptionAcceptResult:
    """Steps 1–6 of the acceptance algorithm (design › Adoption lifecycle)."""
    # 1. Boundary validation (closed models; TM-18).
    if body_dict.get("@type") not in (None, "AdoptionBatch"):
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="Invalid value for '@type': must be 'AdoptionBatch'",
        )
    try:
        body = AdoptionBatchCreate.model_validate(body_dict)
    except ValidationError as exc:
        raise _adoption_validation_error(exc) from exc

    # The batch-size ceiling (the contract pins the platform maximum; a
    # deployment may lower it via the env).
    ceiling = config.adoption_max_entries()
    if len(body.entries) > ceiling:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=(
                f"entries exceeds the adoption batch ceiling of {ceiling} "
                f"entries (GALAXY_INVENTORY_ADOPTION_MAX_ENTRIES)"
            ),
        )

    # 2. Per-entry content validation + assignment resolution at accept time
    #    (content/unassigned faults resolve as the entry's ``rejected`` result
    #    — the batch continues; the recorded decision for D7).
    assignment_cache: dict[str, str | None] = {}
    entry_plans: list[dict[str, Any]] = []
    rejected_count = 0
    for index, entry in enumerate(body.entries):
        reason = _validate_entry_content(entry)
        system_id: str | None = None
        if reason is None:
            system_id = _resolve_assignment_cached(
                entry.inventoryType, assignment_cache
            )
            if system_id is None:
                reason = (
                    f"no source of truth is assigned for "
                    f"{entry.inventoryType} inventory"
                )
        if reason is not None:
            rejected_count += 1
            entry_plans.append(
                {
                    "index": index,
                    "entry": entry,
                    "state": "rejected",
                    "assigned_system_id": system_id,
                    "reason": reason,
                }
            )
        else:
            assert system_id is not None
            entry_plans.append(
                {
                    "index": index,
                    "entry": entry,
                    "state": "pending",
                    "assigned_system_id": system_id,
                    "reason": None,
                }
            )

    # 3. The accept transaction (one DSQL transaction).
    policy = config.retry_config()
    created_at = datetime.now(UTC)
    confirm_by = created_at + timedelta(seconds=policy.dispatch_grace_s)

    def work(conn: Executor) -> tuple[str, OutboxRow, dict[str, Any]]:
        batch_id = repository.insert_adoption_batch(
            conn,
            idempotency_key=idempotency_key,
            entry_count=len(body.entries),
            rejected_count=rejected_count,
        )
        for plan in entry_plans:
            entry = plan["entry"]
            repository.insert_adoption_entry(
                conn,
                batch_id=batch_id,
                entry_index=plan["index"],
                idempotency_key=f"{batch_id}#e{plan['index']}",
                inventory_type=entry.inventoryType,
                customer_id=entry.customerId,
                site_id=entry.siteId,
                inventory_item_id=entry.inventoryItemId,
                payload=entry.model_dump(by_alias=True, exclude_none=True),
                state=str(plan["state"]),
                assigned_system_id=plan["assigned_system_id"],
                last_error=plan["reason"],
                confirm_by=None if plan["state"] == "rejected" else confirm_by,
            )
        batch = repository.load_adoption_batch(conn, batch_id)
        assert batch is not None  # just inserted in this transaction
        row = events.write_adoption_state_event(
            conn, batch=batch, state="accepted", correlation_id=correlation_id
        )
        return batch_id, row, batch

    try:
        batch_id, outbox_row, batch = db.transaction(work, provider=deps.get_provider())
    except psycopg.errors.UniqueViolation:
        # The cross-entry, cross-principal resubmission guard: rollback
        # happened; load the original and return the original 201-shaped
        # result — no second batch, no second event (the delivered
        # duplicate-key path verbatim).
        original = db.transaction(
            lambda conn: repository.load_adoption_batch_by_idempotency_key(
                conn, idempotency_key
            ),
            provider=deps.get_provider(),
        )
        if original is None:
            raise
        original_resource = batch_to_resource(original)
        return AdoptionAcceptResult(
            response=TmfResponse(
                201, original_resource, headers={"Location": original_resource["href"]}
            ),
            outcome="duplicate-key",
            batch_id=str(original["id"]),
        )

    # 4. After commit: publish (failure absorbed — the outbox sweeper recovers).
    events.publish_rows([outbox_row], provider=deps.get_provider())

    # 5. The 201 always reports the creation state (`accepted`) — the rollup
    #    and the inline dispatch outcome are never reflected in the response
    #    and never gate it (the delivered NFR).
    resource = batch_to_resource(batch)
    response = TmfResponse(201, resource, headers={"Location": resource["href"]})

    # 6. The post-accept rollup pass: if NO entry is dispatchable (every entry
    #    rejected), the guarded rollup moves the batch straight to ``failed``
    #    (+ event) — no dispatch, no source-of-truth call. Otherwise the batch
    #    moves ``accepted → inProgress`` (guarded; + event; the dispatch gate).
    if rejected_count == len(body.entries):
        rollup_adoption_batch_state(batch_id, correlation_id=correlation_id)
        return AdoptionAcceptResult(
            response=response, outcome="accepted", batch_id=batch_id
        )

    gate_applied = promote_accepted_batch(
        batch_id, fallback_batch=batch, correlation_id=correlation_id
    )
    if not gate_applied:
        # A concurrent cancel won the race — the batch is cancelled; no
        # dispatch (the per-chunk re-check would stop it anyway).
        return AdoptionAcceptResult(
            response=response, outcome="accepted", batch_id=batch_id
        )

    # 7. The inline chunked dispatch (after commit, same invocation, bounded
    #    by the invocation budget). Its outcome never affects the 201 above.
    dispatch_pending_entries(batch_id, correlation_id=correlation_id)

    return AdoptionAcceptResult(
        response=response, outcome="accepted", batch_id=batch_id
    )


# --------------------------------------------------------------------------
# The two entries
# --------------------------------------------------------------------------


def accept_adoption_batch(request: TmfRequest) -> TmfResponse:
    """The sync entry's core: authorize (fail-closed Cedar), then accept.

    The raw ``Idempotency-Key`` header is the batch's natural key (the
    gateway's principal-scoped effective key is a separate fast path); it is
    required — the delivered gateway raises 400 ``MissingIdempotencyKey``
    before this core runs when it is absent.
    """
    authorize(
        action=SUBMIT_ACTION,
        resource=BATCH_RESOURCE,
        resource_id=None,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    if request.json is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="A JSON request body is required",
        )
    idempotency_key = request.headers.get("idempotency-key", "")
    if not idempotency_key:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="MissingIdempotencyKey")
    correlation = get_correlation()
    correlation_id = correlation.correlation_id if correlation else ""
    result = _accept_adoption(
        request.json, idempotency_key=idempotency_key, correlation_id=correlation_id
    )
    return result.response


def accept_adoption_async(
    body_dict: dict[str, Any],
    *,
    idempotency_key: str,
    correlation_id: str,
) -> AdoptionAcceptResult:
    """The async entry: the **same** accept module, no gateway and no Cedar
    step (the queue policy is the authorization boundary — AR-1/TM-9).

    The ``Idempotency-Key`` message attribute is required and authoritative:
    absent → permanent 400-class rejection (the consumer classifies); the
    ``UNIQUE(idempotency_key)`` guard is the complete cross-entry guard.
    """
    return _accept_adoption(
        body_dict, idempotency_key=idempotency_key, correlation_id=correlation_id
    )


create_handler = tmf_handler(
    accept_adoption_batch,
    idempotency=IdempotencySpec(required=True),
    handler_name="adoptionBatch.create",
    auth=auth_config(),
)


# --------------------------------------------------------------------------
# Cancel + operator retry (design › Adoption lifecycle — task 3.5)
# --------------------------------------------------------------------------


def _load_batch_or_404(batch_id: str) -> dict[str, Any]:
    def work(conn: Executor) -> dict[str, Any] | None:
        return repository.load_adoption_batch(conn, batch_id)

    batch = db.transaction(work, provider=deps.get_provider())
    if batch is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return batch


def cancel_adoption_batch_cmd(batch_id: str, *, correlation_id: str) -> TmfResponse:
    """Cancel a batch: guarded ``accepted → cancelled`` (+ event) — **no call
    to any source of truth**, entries untouched. Already ``cancelled`` →
    no-op 200 (the original resource); ``inProgress`` → 409
    ``PastPointOfNoReturn`` naming the dispatched/adopted entry count
    (dispatched entries are **not** recalled); a rolled-up state → 409
    ``StateConflict`` (the contract's cancel description)."""
    batch = _load_batch_or_404(batch_id)
    cancelled_at = datetime.now(UTC)

    def work(conn: Executor) -> tuple[bool, list[OutboxRow]]:
        applied = repository.cancel_adoption_batch(
            conn, batch_id, cancelled_at=cancelled_at
        )
        if not applied:
            return False, []
        fresh = repository.load_adoption_batch(conn, batch_id) or batch
        row = events.write_adoption_state_event(
            conn, batch=fresh, state="cancelled", correlation_id=correlation_id
        )
        return True, [row]

    applied, rows = db.transaction(work, provider=deps.get_provider())
    if applied:
        events.publish_rows(rows, provider=deps.get_provider())
        fresh = _load_batch_or_404(batch_id)
        return TmfResponse(200, batch_to_resource(fresh))

    fresh = _load_batch_or_404(batch_id)
    if fresh["state"] == "cancelled":
        # No-op 200 — the original resource.
        return TmfResponse(200, batch_to_resource(fresh))
    if fresh["state"] == "inProgress":
        dispatched_count = db.transaction(
            lambda conn: (
                repository.count_adoption_entries(conn, batch_id, state="dispatched")
                + repository.count_adoption_entries(conn, batch_id, state="adopted")
            ),
            provider=deps.get_provider(),
        )
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="PastPointOfNoReturn",
            message=(
                f"Batch is in state 'inProgress' — past the point of no "
                f"return ({dispatched_count} entry/entries dispatched or "
                "adopted); dispatched entries are not recalled and the batch "
                "runs to its rollup state"
            ),
        )
    raise TmfApiError(
        TmfErrorKind.STATE_CONFLICT,
        reason="StateConflict",
        message=(f"Batch is in state '{fresh['state']}' (rolled up); cannot cancel"),
    )


def retry_adoption_batch_cmd(batch_id: str, *, correlation_id: str) -> TmfResponse:
    """Operator retry: valid only when the batch has ≥ 1 ``failed`` entry
    (else 409 ``StateConflict`` — ``rejected`` entries are terminal and are
    **not** retryable). Each ``failed`` entry re-enters dispatch with the
    **same per-entry key** (attempts continue, ``confirm_by`` reset), the
    batch re-enters ``inProgress`` (guarded; + event) and the failed entries
    are re-dispatched inline (bounded chunk) with the sweeper continuing."""
    batch = _load_batch_or_404(batch_id)
    failed_entries = [
        entry
        for entry in db.transaction(
            lambda conn: repository.list_adoption_entries_for_batch(conn, batch_id),
            provider=deps.get_provider(),
        )
        if entry["state"] == "failed"
    ]
    if not failed_entries:
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=(
                "Retry requires at least one 'failed' entry; 'rejected' "
                "entries are terminal and not retryable"
            ),
        )
    if batch["state"] not in ("partial", "failed", "inProgress"):
        # A cancelled / accepted / rolled-up-completed batch is not retryable
        # (the contract: "a cancelled or pre-dispatch batch is likewise 409").
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=(
                f"Batch is in state '{batch['state']}'; only a batch with "
                "failed entries (partial, failed or inProgress) can be "
                "retried"
            ),
        )
    policy = config.retry_config()
    now = datetime.now(UTC)
    confirm_by = now + timedelta(seconds=policy.dispatch_grace_s)
    failed_ids = [str(entry["id"]) for entry in failed_entries]

    def work(conn: Executor) -> tuple[bool, list[OutboxRow]]:
        # The batch re-enters inProgress (guarded; from partial/failed — an
        # already-inProgress batch needs no transition and emits no event).
        if batch["state"] in ("partial", "failed"):
            applied = repository.reenter_adoption_batch_in_progress(
                conn, batch_id, expected_states=("partial", "failed")
            )
            if not applied:
                return False, []
            fresh = repository.load_adoption_batch(conn, batch_id) or batch
            row = events.write_adoption_state_event(
                conn, batch=fresh, state="inProgress", correlation_id=correlation_id
            )
            rows = [row]
        else:
            rows = []
        for entry_id in failed_ids:
            repository.requeue_adoption_entry(conn, entry_id, confirm_by=confirm_by)
        return True, rows

    applied, rows = db.transaction(work, provider=deps.get_provider())
    if not applied:
        fresh = _load_batch_or_404(batch_id)
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=(
                f"Retry lost a state race; batch is in state "
                f"'{fresh['state']}' — re-read the batch"
            ),
        )
    events.publish_rows(rows, provider=deps.get_provider())

    # The failed entries re-dispatch inline (bounded chunk) with the SAME
    # per-entry key — the source of truth applies each entry exactly once.
    dispatch_pending_entries(
        batch_id, correlation_id=correlation_id, entry_ids=failed_ids
    )

    fresh = _load_batch_or_404(batch_id)
    return TmfResponse(200, batch_to_resource(fresh))


# --------------------------------------------------------------------------
# The read handlers (task 4.2 — the fail-closed viewAdoptionBatch gate)
# --------------------------------------------------------------------------

#: The ``fields=`` allow-lists (contract › AdoptionBatch / AdoptionEntry).
_BATCH_FIELDS_ALLOWLIST = frozenset(
    {
        "id",
        "href",
        "@type",
        "state",
        "entryCount",
        "adoptedCount",
        "rejectedCount",
        "failedCount",
        "dispatchedAt",
        "cancelledAt",
        "createdAt",
        "updatedAt",
    }
)
_BATCH_REQUIRED_FIELDS = (
    "id",
    "href",
    "@type",
    "state",
    "entryCount",
    "adoptedCount",
    "rejectedCount",
    "failedCount",
    "createdAt",
    "updatedAt",
)
_ENTRY_FIELDS_ALLOWLIST = frozenset(
    {
        "id",
        "href",
        "@type",
        "batchId",
        "entryIndex",
        "inventoryType",
        "customerId",
        "siteId",
        "inventoryItemId",
        "result",
        "externalRef",
        "lastError",
        "attempts",
        "dispatchedAt",
        "confirmedAt",
        "createdAt",
        "updatedAt",
    }
)
_ENTRY_REQUIRED_FIELDS = (
    "id",
    "href",
    "@type",
    "batchId",
    "entryIndex",
    "inventoryType",
    "customerId",
    "result",
    "attempts",
    "createdAt",
    "updatedAt",
)

#: The adoption batch/entry states + results (the filter enums).
_BATCH_STATES = frozenset(
    {"accepted", "inProgress", "completed", "partial", "failed", "cancelled"}
)
_ENTRY_RESULTS = frozenset({"pending", "dispatched", "adopted", "rejected", "failed"})
_INVENTORY_TYPES = frozenset({"product", "service", "resource"})


def _authorize_view(resource: str) -> None:
    """The fail-closed ``viewAdoptionBatch`` gate (SR-TM-1): deny → 403 +
    audit; VP error → 503 ``PolicyServiceUnavailable``, never access.
    ``customerProjectManager`` and system clients are excluded by the seeded
    policy (the threat-model §8.4 pinned regression)."""
    authorize(
        action=VIEW_ACTION,
        resource=resource,
        resource_id=None,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _authorize_manage(batch_id: str) -> None:
    authorize(
        action=MANAGE_ACTION,
        resource=BATCH_RESOURCE,
        resource_id=batch_id,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _correlation_id() -> str:
    correlation = get_correlation()
    return correlation.correlation_id if correlation else ""


def _bounded_param(request: TmfRequest, name: str) -> str | None:
    """The contract's ``maxLength: 256`` mirror (SR-TM-2) on the adoption
    filter params."""
    from inventory_sync.installed_base import FILTER_MAX_LENGTH

    raw = request.query.get(name)
    if raw is None:
        return None
    if len(raw) > FILTER_MAX_LENGTH:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"'{name}' must be at most {FILTER_MAX_LENGTH} characters",
        )
    return raw


def _path_id(request: TmfRequest, family: str) -> str:
    from inventory_sync.updates import path_param

    return path_param(request, family)


def _select(
    resource: dict[str, Any],
    fields: list[str],
    allowlist: frozenset[str],
    required: tuple[str, ...],
) -> dict[str, Any]:
    from inventory_sync.updates import select_fields

    return select_fields(resource, fields, allowlist, required)


def _list_batches_core(request: TmfRequest) -> TmfResponse:
    _authorize_view(BATCH_RESOURCE)
    from inventory_sync.updates import paging, parse_fields

    offset, limit = paging(request)
    fields = parse_fields(request)
    for field in fields:
        if field not in _BATCH_FIELDS_ALLOWLIST:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"'{field}' is not a selectable attribute",
            )
    state = _bounded_param(request, "state")
    if state is not None and state not in _BATCH_STATES:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"Unknown state '{state}'",
        )

    def work(conn: Executor) -> tuple[int, list[dict[str, Any]]]:
        return repository.list_adoption_batches(
            conn, state=state, offset=offset, limit=limit
        )

    total, batches = db.transaction(work, provider=deps.get_provider())
    resources = [
        _select(
            batch_to_resource(batch),
            fields,
            _BATCH_FIELDS_ALLOWLIST,
            _BATCH_REQUIRED_FIELDS,
        )
        for batch in batches
    ]
    return TmfResponse(
        200,
        resources,
        headers={
            "X-Total-Count": str(total),
            "X-Result-Count": str(len(resources)),
        },
    )


def _get_batch_core(request: TmfRequest) -> TmfResponse:
    _authorize_view(BATCH_RESOURCE)
    from inventory_sync.updates import parse_fields

    batch_id = _path_id(request, "adoptionBatch")
    try:
        uuid.UUID(batch_id)
    except ValueError:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from None
    batch = _load_batch_or_404(batch_id)
    fields = parse_fields(request)
    resource = _select(
        batch_to_resource(batch),
        fields,
        _BATCH_FIELDS_ALLOWLIST,
        _BATCH_REQUIRED_FIELDS,
    )
    return TmfResponse(200, resource)


def _cancel_core(request: TmfRequest) -> TmfResponse:
    batch_id = _path_id(request, "adoptionBatch")
    _authorize_manage(batch_id)
    return cancel_adoption_batch_cmd(batch_id, correlation_id=_correlation_id())


def _retry_core(request: TmfRequest) -> TmfResponse:
    batch_id = _path_id(request, "adoptionBatch")
    _authorize_manage(batch_id)
    return retry_adoption_batch_cmd(batch_id, correlation_id=_correlation_id())


def _list_entries_core(request: TmfRequest) -> TmfResponse:
    _authorize_view(ENTRY_RESOURCE)
    from inventory_sync.updates import paging, parse_fields

    offset, limit = paging(request)
    fields = parse_fields(request)
    for field in fields:
        if field not in _ENTRY_FIELDS_ALLOWLIST:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message=f"'{field}' is not a selectable attribute",
            )
    batch_id = _bounded_param(request, "batchId")
    if batch_id is not None:
        # RC-IB-3: the filter is contract-declared as a plain string, but the
        # column is uuid — a schema-valid non-UUID value must answer 400
        # InvalidInput at the boundary, never a contained 500 (the by-id
        # handlers validate the same way).
        try:
            uuid.UUID(batch_id)
        except ValueError:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="'batchId' must be a UUID",
            ) from None
    result = _bounded_param(request, "result")
    inventory_type = _bounded_param(request, "inventoryType")
    if result is not None and result not in _ENTRY_RESULTS:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"Unknown result '{result}'",
        )
    if inventory_type is not None and inventory_type not in _INVENTORY_TYPES:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message=f"Unknown inventoryType '{inventory_type}'",
        )

    def work(conn: Executor) -> tuple[int, list[dict[str, Any]]]:
        return repository.list_adoption_entries(
            conn,
            batch_id=batch_id,
            result=result,
            inventory_type=inventory_type,
            offset=offset,
            limit=limit,
        )

    total, entries = db.transaction(work, provider=deps.get_provider())
    resources = [
        _select(
            entry_to_resource(entry),
            fields,
            _ENTRY_FIELDS_ALLOWLIST,
            _ENTRY_REQUIRED_FIELDS,
        )
        for entry in entries
    ]
    return TmfResponse(
        200,
        resources,
        headers={
            "X-Total-Count": str(total),
            "X-Result-Count": str(len(resources)),
        },
    )


def _get_entry_core(request: TmfRequest) -> TmfResponse:
    _authorize_view(ENTRY_RESOURCE)
    from inventory_sync.updates import parse_fields

    entry_id = _path_id(request, "adoptionEntry")
    try:
        uuid.UUID(entry_id)
    except ValueError:
        raise TmfApiError(TmfErrorKind.NOT_FOUND) from None

    def work(conn: Executor) -> dict[str, Any] | None:
        return repository.load_adoption_entry(conn, entry_id)

    entry = db.transaction(work, provider=deps.get_provider())
    if entry is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    fields = parse_fields(request)
    resource = _select(
        entry_to_resource(entry),
        fields,
        _ENTRY_FIELDS_ALLOWLIST,
        _ENTRY_REQUIRED_FIELDS,
    )
    return TmfResponse(200, resource)


list_batches_handler = tmf_handler(
    _list_batches_core, handler_name="adoptionBatch.list", auth=auth_config()
)
get_batch_handler = tmf_handler(
    _get_batch_core, handler_name="adoptionBatch.get", auth=auth_config()
)
cancel_batch_handler = tmf_handler(
    _cancel_core,
    idempotency=IdempotencySpec(required=False),
    handler_name="adoptionBatch.cancel",
    auth=auth_config(),
)
retry_batch_handler = tmf_handler(
    _retry_core,
    idempotency=IdempotencySpec(required=False),
    handler_name="adoptionBatch.retry",
    auth=auth_config(),
)
list_entries_handler = tmf_handler(
    _list_entries_core, handler_name="adoptionEntry.list", auth=auth_config()
)
get_entry_handler = tmf_handler(
    _get_entry_core, handler_name="adoptionEntry.get", auth=auth_config()
)
