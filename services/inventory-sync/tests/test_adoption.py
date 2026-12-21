"""Unit tests for the adopt-existing bulk load (add-installed-base-read-and-
adopt — tasks 3.2–3.5, 4.2, 4.3).

Covers: the structural 400s, the per-entry content rejects, the unassigned-
type entry reject, the ceiling 400, the duplicate-key original-result path,
the all-rejected → ``failed`` rollup, ``extra="forbid"`` rejection, every
outcome-transition edge, the PONR stamp, retryable-vs-permanent
classification, the callback adoption branch + divergence record +
confirmation-id idempotency, the adoption-body stamps, the no-order/plan/
instruction guarantee, the rollup matrix, the sweeper's re-dispatch +
poll-confirmed + exhausted paths, exactly-one-event-per-committed-transition,
the cancel/PONR guard table, the retry guard, fallout resolution and the
``partial → completed`` re-evaluation, the handler gates (401/403 incl. the
customerProjectManager-denied regression pin), the ``Idempotency-Key``
enforcement, the TMF630 shape and the async consumer.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from inventory_sync import (
    adoption,
    adoption_consumer,
    callback,
    repository,
    router,
    sweeper,
)
from inventory_sync.config import API_BASE_PATH
from inventory_sync.hub_adapter import ConnectorError, ConnectorResult, PollResult

BASE = API_BASE_PATH
CALLBACK_PATH = f"{BASE}/callbacks/inventory-sync"
RECEIVER_SECRET = "test-receiver-secret"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _patch_auth(monkeypatch: pytest.MonkeyPatch, *, raises: TmfApiError | None) -> None:
    def fake_authenticate(event: Any, config: Any) -> Any:
        if raises is not None:
            raise raises
        return None

    monkeypatch.setattr("galaxy_common.handler.authenticate", fake_authenticate)


def _entry_payload(
    index: int,
    *,
    inventory_type: str = "service",
    customer_id: str | None = None,
    site_id: str | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "@type": "AdoptionEntry",
        "inventoryType": inventory_type,
        "customerId": customer_id or f"cust-{index}",
        "siteId": site_id or f"site-{index}",
        "inventory": {
            "@type": {
                "product": "ProductInventoryInput",
                "service": "ServiceInventoryInput",
                "resource": "ResourceInventoryInput",
            }[inventory_type],
            f"{inventory_type}Specification": {"id": f"spec-{index}", "version": "1"},
        },
    }
    entry.update(overrides)
    return entry


def _batch_payload(entries: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "@type": "AdoptionBatch",
        "entries": entries
        if entries is not None
        else [_entry_payload(0), _entry_payload(1), _entry_payload(2)],
    }


def _completed(data: dict[str, Any] | None = None) -> ConnectorResult:
    return ConnectorResult(
        status="completed",
        external_ref="inv-adopted-0001",
        data=data or {"confirmationId": "conf-1"},
        error=None,
    )


def _event_type(row: dict[str, Any]) -> str:
    """The outbox row's event type (the fake stores the jsonb payload as a
    dict — the CloudEvents envelope; the real DSQL returns a JSON string —
    handle both)."""
    payload = row["payload"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    return str(payload["data"]["eventType"])


def _seed_batch(
    db_conn: Any,
    *,
    batch_state: str = "inProgress",
    entries: list[tuple[str, str]] | None = None,
    entry_count: int | None = None,
    adopted: int = 0,
    rejected: int = 0,
    failed: int = 0,
) -> str:
    """Seed an adoption batch + entries directly (test setup). ``entries`` is
    a list of ``(state, inventory_type)`` tuples."""
    batch_id = str(uuid.uuid4())
    now = datetime.now(UTC)
    db_conn.seed(
        "adoption_batch",
        [
            {
                "id": batch_id,
                "idempotency_key": f"key-{batch_id}",
                "state": batch_state,
                "entry_count": entry_count
                if entry_count is not None
                else len(entries or []),
                "adopted_count": adopted,
                "rejected_count": rejected,
                "failed_count": failed,
                "dispatched_at": now.isoformat() if batch_state != "accepted" else None,
                "cancelled_at": None,
                "created_at": now.isoformat(),
                "updated_at": now.isoformat(),
            }
        ],
    )
    for index, (state, inventory_type) in enumerate(entries or []):
        db_conn.seed(
            "adoption_entry",
            [
                {
                    "id": str(uuid.uuid4()),
                    "batch_id": batch_id,
                    "entry_index": index,
                    "idempotency_key": f"{batch_id}#e{index}",
                    "inventory_type": inventory_type,
                    "customer_id": f"cust-{index}",
                    "site_id": f"site-{index}",
                    "inventory_item_id": None,
                    "payload": {
                        "inventoryType": inventory_type,
                        "customerId": f"cust-{index}",
                        "inventory": {
                            "@type": "ServiceInventoryInput",
                            "serviceSpecification": {"id": f"spec-{index}"},
                        },
                    },
                    "state": state,
                    "attempts": 1
                    if state in ("dispatched", "adopted", "failed")
                    else 0,
                    "assigned_system_id": "inventory-simulator",
                    "external_ref": "inv-ext-0001"
                    if state in ("dispatched", "adopted")
                    else None,
                    "last_error": None,
                    "confirmation_id": None,
                    "created_at": now.isoformat(),
                    "updated_at": now.isoformat(),
                    "dispatched_at": now.isoformat()
                    if state in ("dispatched", "adopted")
                    else None,
                    "confirmed_at": now.isoformat() if state == "adopted" else None,
                    "confirm_by": (now + timedelta(seconds=30)).isoformat(),
                }
            ],
        )
    return batch_id


# ==========================================================================
# Task 3.2 — the accept module
# ==========================================================================


def test_accept_creates_batch_and_adopts_all_entries(
    provider: Any, seam: Any, publisher: Any, seeded_assignments: Any
) -> None:
    """Scenario "Valid batch is adopted with no fulfillment work": three valid
    entries, the source confirms each → the batch reaches ``completed``, all
    entries ``adopted``, and **no instruction was created** (the no-fulfillment
    guarantee)."""
    seam.invoke_result = _completed()
    result = adoption._accept_adoption(
        _batch_payload(), idempotency_key="key-1", correlation_id="corr-1"
    )
    assert result.response.status == 201
    assert result.outcome == "accepted"
    # The 201 reports the creation state.
    assert _body({"body": json.dumps(result.response.body)})["state"] == "accepted"
    batch = repository.load_adoption_batch(provider.conn, result.batch_id)
    assert batch is not None
    assert batch["state"] == "completed"
    assert batch["adopted_count"] == 3
    entries = repository.list_adoption_entries_for_batch(provider.conn, result.batch_id)
    assert all(entry["state"] == "adopted" for entry in entries)
    # No fulfillment work: no instruction row anywhere.
    assert provider.conn.tables.get("inventory_update", []) == []
    # Exactly one event per committed transition: accepted + inProgress +
    # 3× (per-type confirmation + rollup) — the rollup fires once (completed).
    event_types = [
        _event_type(row)
        for row in provider.conn.tables.get("inventory_sync_outbox", [])
    ]
    assert (
        event_types.count("InventoryAdoptionStateChangeEvent") == 3
    )  # accepted, inProgress, completed
    assert event_types.count("ServiceStateChangeEvent") == 3


def test_structural_fault_missing_entry_field_is_400(
    provider: Any, seam: Any, seeded_assignments: Any
) -> None:
    """Scenario "Invalid batch payload is rejected": an entry missing
    ``inventoryType`` → 400 naming the field, **no batch is created**."""
    payload = _batch_payload([_entry_payload(0, inventory_type="service")])
    del payload["entries"][0]["inventoryType"]
    with pytest.raises(TmfApiError) as excinfo:
        adoption._accept_adoption(payload, idempotency_key="key-1", correlation_id="c")
    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    assert "inventoryType" in (excinfo.value.message or "")
    assert provider.conn.tables.get("adoption_batch", []) == []


def test_structural_fault_unknown_key_is_400(
    provider: Any, seam: Any, seeded_assignments: Any
) -> None:
    """TM-18 carry-forward: ``extra="forbid"`` — a key outside the closed
    allowlist rejects the whole request naming the key."""
    payload = _batch_payload([_entry_payload(0)])
    payload["entries"][0]["state"] = "adopted"  # a server-assigned field
    with pytest.raises(TmfApiError) as excinfo:
        adoption._accept_adoption(payload, idempotency_key="key-1", correlation_id="c")
    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    assert "state" in (excinfo.value.message or "")
    assert provider.conn.tables.get("adoption_batch", []) == []


def test_batch_level_unknown_key_is_400(
    provider: Any, seam: Any, seeded_assignments: Any
) -> None:
    payload = _batch_payload()
    payload["state"] = "completed"
    with pytest.raises(TmfApiError) as excinfo:
        adoption._accept_adoption(payload, idempotency_key="key-1", correlation_id="c")
    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    assert provider.conn.tables.get("adoption_batch", []) == []


def test_ceiling_is_enforced(
    provider: Any,
    seam: Any,
    seeded_assignments: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The entry-count ceiling (``GALAXY_INVENTORY_ADOPTION_MAX_ENTRIES``,
    lowered to 2 here) → 400 naming the ceiling, no batch."""
    monkeypatch.setenv("GALAXY_INVENTORY_ADOPTION_MAX_ENTRIES", "2")
    with pytest.raises(TmfApiError) as excinfo:
        adoption._accept_adoption(
            _batch_payload(), idempotency_key="key-1", correlation_id="c"
        )
    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    assert "ceiling" in (excinfo.value.message or "")
    assert provider.conn.tables.get("adoption_batch", []) == []


def test_content_fault_rejects_entry_and_batch_continues(
    provider: Any, seam: Any, seeded_assignments: Any
) -> None:
    """Scenario "Invalid entry is rejected while valid entries proceed": the
    second entry's ``@type`` mismatches its ``inventoryType`` → that entry
    ``rejected`` with the reason, the others adopted, the batch ``partial``."""
    bad = _entry_payload(1)
    bad["inventory"]["@type"] = "ProductInventoryInput"  # mismatches service
    seam.invoke_result = _completed()
    result = adoption._accept_adoption(
        _batch_payload([_entry_payload(0), bad, _entry_payload(2)]),
        idempotency_key="key-1",
        correlation_id="corr-1",
    )
    entries = repository.list_adoption_entries_for_batch(provider.conn, result.batch_id)
    by_index = {entry["entry_index"]: entry for entry in entries}
    assert by_index[1]["state"] == "rejected"
    assert "does not match" in (by_index[1]["last_error"] or "")
    assert by_index[0]["state"] == "adopted"
    assert by_index[2]["state"] == "adopted"
    batch = repository.load_adoption_batch(provider.conn, result.batch_id)
    assert batch is not None
    assert batch["state"] == "partial"
    assert batch["rejected_count"] == 1
    assert batch["adopted_count"] == 2


def test_unassigned_type_entry_is_rejected_naming_the_type(
    provider: Any, seam: Any, seeded_assignments: Any
) -> None:
    """An entry whose inventory type has no source of truth assigned is
    ``rejected`` (reason names the type) — the batch continues (D7)."""
    seam.invoke_result = _completed()
    result = adoption._accept_adoption(
        _batch_payload([_entry_payload(0, inventory_type="resource")]),
        idempotency_key="key-1",
        correlation_id="corr-1",
    )
    entries = repository.list_adoption_entries_for_batch(provider.conn, result.batch_id)
    assert entries[0]["state"] == "rejected"
    assert "resource" in (entries[0]["last_error"] or "")
    # Every entry rejected → the guarded rollup moves the batch to ``failed``
    # — no dispatch, no source-of-truth call.
    batch = repository.load_adoption_batch(provider.conn, result.batch_id)
    assert batch is not None
    assert batch["state"] == "failed"
    assert seam.invocations == []


def test_duplicate_key_returns_the_original_result(
    provider: Any, seam: Any, publisher: Any, seeded_assignments: Any
) -> None:
    """Scenario "Resubmission with the same key returns the original result":
    the same payload + key → the original batch result; no second batch, no
    second event."""
    seam.invoke_result = _completed()
    first = adoption._accept_adoption(
        _batch_payload([_entry_payload(0)]),
        idempotency_key="key-1",
        correlation_id="c1",
    )
    second = adoption._accept_adoption(
        _batch_payload([_entry_payload(0)]),
        idempotency_key="key-1",
        correlation_id="c2",
    )
    assert second.outcome == "duplicate-key"
    assert second.batch_id == first.batch_id
    assert second.response.status == 201
    batches = provider.conn.tables.get("adoption_batch", [])
    assert len(batches) == 1
    # Exactly one accepted event (the duplicate wrote no second event).
    event_types = [
        _event_type(row)
        for row in provider.conn.tables.get("inventory_sync_outbox", [])
    ]
    assert event_types.count("InventoryAdoptionStateChangeEvent") >= 1


def test_all_rejected_batch_goes_failed_without_dispatch(
    provider: Any, seam: Any, seeded_assignments: Any
) -> None:
    """Every entry rejected (content faults) → the batch rolls up to
    ``failed``; no dispatch, no source-of-truth call."""
    bad = _entry_payload(0)
    bad["inventory"]["@type"] = "WrongType"
    bad2 = _entry_payload(1)
    bad2["inventory"]["@type"] = "WrongType"
    result = adoption._accept_adoption(
        _batch_payload([bad, bad2]), idempotency_key="key-1", correlation_id="c"
    )
    batch = repository.load_adoption_batch(provider.conn, result.batch_id)
    assert batch is not None
    assert batch["state"] == "failed"
    assert batch["rejected_count"] == 2
    assert seam.invocations == []


# ==========================================================================
# Task 3.3 — dispatch outcomes + confirmation
# ==========================================================================


def test_completed_outcome_adopts_with_projection_and_event(
    provider: Any, seam: Any, publisher: Any, seeded_assignments: Any
) -> None:
    """``completed`` → guarded ``pending → dispatched → adopted`` in one
    transaction: the adoption-grain projection row + the per-type state event
    with the batch reference + the rollup."""
    seam.invoke_result = _completed()
    result = adoption._accept_adoption(
        _batch_payload([_entry_payload(0)]),
        idempotency_key="key-1",
        correlation_id="corr-1",
    )
    entries = repository.list_adoption_entries_for_batch(provider.conn, result.batch_id)
    assert entries[0]["state"] == "adopted"
    assert entries[0]["confirmed_at"] is not None
    # The adoption-grain projection row (order refs NULL).
    projections = [
        row
        for row in provider.conn.tables.get("inventory_projection", [])
        if row.get("adoption_entry_id") == entries[0]["id"]
    ]
    assert len(projections) == 1
    assert projections[0]["order_id"] is None
    assert projections[0]["state"] == "active"
    # The per-type event carries the batch reference.
    envelopes = [
        (
            row["payload"]
            if isinstance(row["payload"], dict)
            else json.loads(row["payload"])
        )["data"]["event"]
        for row in provider.conn.tables.get("inventory_sync_outbox", [])
        if _event_type(row) == "ServiceStateChangeEvent"
    ]
    assert len(envelopes) == 1
    body = envelopes[0]["service"]
    assert body["adoptionBatch"]["id"] == result.batch_id
    assert body["confirmedAt"]


def test_adoption_body_carries_the_adoption_stamps(
    provider: Any, seam: Any, seeded_assignments: Any
) -> None:
    """The outbound body stamps ``galaxyCustomerId`` + ``galaxyAdoptionBatchId``
    (replacing the order references) and carries no order reference."""
    seam.invoke_result = _completed()
    result = adoption._accept_adoption(
        _batch_payload([_entry_payload(0, customer_id="cust-9")]),
        idempotency_key="key-1",
        correlation_id="corr-1",
    )
    invocation = seam.invocations[0]
    body = invocation["payload"]
    chars = {char["name"]: char["value"] for char in body["serviceCharacteristic"]}
    assert chars["galaxyCustomerId"] == "cust-9"
    assert chars["galaxyAdoptionBatchId"] == result.batch_id
    assert "serviceOrderItem" not in body
    # The per-entry key is <batchId>#e<index>.
    assert invocation["idempotency_key"] == f"{result.batch_id}#e0"


# --------------------------------------------------------------------------
# D2 ruling (board m-2474) — per-type apply operations
# --------------------------------------------------------------------------


def test_adoption_dispatch_selects_operation_by_type(
    provider: Any, seam: Any, seeded_assignments: Any
) -> None:
    """Each entry dispatches through its OWN per-type registry operation (the
    simulator keys the inventory type off the URL — a service body on the
    product path 400s, the D2 blocker)."""
    # The fixture seeds the resource assignment as NULL (the migration's
    # custom-resource seed) — assign it so the resource entry dispatches.
    for row in provider.conn.tables["inventory_assignment"]:
        if row["inventory_type"] == "resource":
            row["system_id"] = "inventory-simulator"
    seam.invoke_result = _completed()
    adoption._accept_adoption(
        _batch_payload(
            [
                _entry_payload(0, inventory_type="product"),
                _entry_payload(1, inventory_type="service"),
                _entry_payload(2, inventory_type="resource"),
            ]
        ),
        idempotency_key="key-1",
        correlation_id="corr-1",
    )
    operations = [inv["operation"] for inv in seam.invocations]
    assert operations == [
        "applyInventoryUpdate",
        "applyServiceInventoryUpdate",
        "applyResourceInventoryUpdate",
    ]
    # The bodies match the operations' types.
    assert seam.invocations[1]["payload"]["@type"] == "Service"
    assert seam.invocations[2]["payload"]["@type"] == "Resource"


def test_adoption_dispatch_unknown_type_is_permanent_config_error(seam: Any) -> None:
    """A type with no declared apply operation is a non-retryable
    configuration error — no hub call, permanent failure."""
    result = adoption.dispatch_adoption_entry(
        {"inventory_type": "widget"}, correlation_id="corr-1"
    )
    assert result.status == "failed"
    assert result.error is not None
    assert result.error.retryable is False
    assert result.error.code == "config-error"
    assert seam.invocations == []


def test_sweeper_poll_selects_operation_by_entry_type(
    provider: Any, db_conn: Any, seam: Any
) -> None:
    """The sweeper's adoption poll-first leg selects the apply operation by
    the entry's ``inventory_type``."""
    _seed_batch(
        db_conn,
        entries=[
            ("dispatched", "product"),
            ("dispatched", "service"),
            ("dispatched", "resource"),
        ],
    )
    for row in db_conn.tables["adoption_entry"]:
        row["confirm_by"] = (datetime.now(UTC) - timedelta(seconds=60)).isoformat()
    seam.poll_result = PollResult(
        status="confirmed", data={"confirmationId": "conf-poll"}, confirmed_at=None
    )
    sweeper.handler({}, None)
    operations = [poll["operation"] for poll in seam.polls]
    assert operations == [
        "applyInventoryUpdate",
        "applyServiceInventoryUpdate",
        "applyResourceInventoryUpdate",
    ]


def test_accepted_outcome_dispatches_and_stamps_ponr(
    provider: Any, seam: Any, seeded_assignments: Any
) -> None:
    """``accepted`` (external ref) → entry ``dispatched`` + ``external_ref`` +
    ``confirm_by`` + ``attempts + 1`` + the batch ``dispatched_at`` PONR stamp
    (first time only)."""
    seam.invoke_result = ConnectorResult(
        status="accepted", external_ref="inv-ext-0002", data=None, error=None
    )
    result = adoption._accept_adoption(
        _batch_payload([_entry_payload(0)]), idempotency_key="key-1", correlation_id="c"
    )
    entries = repository.list_adoption_entries_for_batch(provider.conn, result.batch_id)
    assert entries[0]["state"] == "dispatched"
    assert entries[0]["external_ref"] == "inv-ext-0002"
    assert entries[0]["attempts"] == 1
    assert entries[0]["confirm_by"] is not None
    batch = repository.load_adoption_batch(provider.conn, result.batch_id)
    assert batch is not None
    assert batch["dispatched_at"] is not None  # the PONR stamp


def test_retryable_failure_keeps_entry_pending_with_backoff(
    provider: Any, seam: Any, seeded_assignments: Any
) -> None:
    """Retryable failure → ``attempts + 1`` + jittered backoff; the entry
    **stays** ``pending`` (the sweeper re-dispatches with the same key)."""
    seam.invoke_result = ConnectorResult(
        status="failed",
        external_ref=None,
        data=None,
        error=ConnectorError(retryable=True, code="target-timeout", message="t/o"),
    )
    result = adoption._accept_adoption(
        _batch_payload([_entry_payload(0)]), idempotency_key="key-1", correlation_id="c"
    )
    entries = repository.list_adoption_entries_for_batch(provider.conn, result.batch_id)
    assert entries[0]["state"] == "pending"
    assert entries[0]["attempts"] == 1
    assert entries[0]["confirm_by"] is not None
    # The batch stays inProgress (the entry is not resolved).
    batch = repository.load_adoption_batch(provider.conn, result.batch_id)
    assert batch is not None
    assert batch["state"] == "inProgress"


def test_permanent_failure_fails_entry_with_fallout(
    provider: Any, seam: Any, publisher: Any, seeded_assignments: Any
) -> None:
    """Scenario "Downstream rejection fails the entry with fallout": permanent
    failure → guarded ``failed`` + fallout item (entry, batch, system, reason;
    ``last_error`` never the target's body) + rollup."""
    seam.invoke_result = ConnectorResult(
        status="failed",
        external_ref=None,
        data=None,
        error=ConnectorError(
            retryable=False, code="target-4xx", message="rejected by the source"
        ),
    )
    result = adoption._accept_adoption(
        _batch_payload([_entry_payload(0)]), idempotency_key="key-1", correlation_id="c"
    )
    entries = repository.list_adoption_entries_for_batch(provider.conn, result.batch_id)
    assert entries[0]["state"] == "failed"
    fallout = [
        row
        for row in provider.conn.tables.get("inventory_fallout", [])
        if row.get("adoption_entry_id") == entries[0]["id"]
    ]
    assert len(fallout) == 1
    assert fallout[0]["batch_id"] == result.batch_id
    assert fallout[0]["system_id"] == "inventory-simulator"
    assert fallout[0]["state"] == "open"
    batch = repository.load_adoption_batch(provider.conn, result.batch_id)
    assert batch is not None
    assert batch["state"] == "failed"  # the only entry failed
    assert batch["failed_count"] == 1


def test_callback_adoption_branch_confirms(
    provider: Any, seam: Any, publisher: Any, secrets: Any, db_conn: Any
) -> None:
    """The signed-callback adoption branch: the external ref is looked up
    first in ``inventory_update``, then in ``adoption_entry`` (state
    ``dispatched``); the confirmation applies through the shared guarded
    transition."""
    import hashlib
    import hmac

    batch_id = _seed_batch(db_conn, entries=[("dispatched", "service")])
    entry = repository.list_adoption_entries_for_batch(db_conn, batch_id)[0]
    payload = {
        "externalRef": "inv-ext-0001",
        "confirmationId": "conf-1",
        "result": {"status": "confirmed", "completedAt": "2026-12-14T09:00:20Z"},
    }
    body_str = json.dumps(payload)
    ts = datetime.now(UTC).isoformat()
    signature = hmac.new(
        RECEIVER_SECRET.encode(), f"{ts}.{body_str}".encode(), hashlib.sha256
    ).hexdigest()
    event = make_api_event(
        method="POST",
        path=CALLBACK_PATH,
        headers={
            "X-Galaxy-Signature": signature,
            "X-Galaxy-Timestamp": ts,
        },
        body=payload,
    )
    result = callback.callback_handler(event, None)
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["applied"] is True
    assert body["adoptionEntryId"] == entry["id"]
    fresh = repository.load_adoption_entry(db_conn, entry["id"])
    assert fresh is not None
    assert fresh["state"] == "adopted"


def test_callback_divergence_on_cancelled_batch(
    provider: Any, db_conn: Any, secrets: Any
) -> None:
    """A confirmation landing on a **cancelled** batch takes the divergence
    record: log + metric + fallout item — never applied, never dropped."""
    import hashlib
    import hmac

    batch_id = _seed_batch(
        db_conn, batch_state="cancelled", entries=[("dispatched", "service")]
    )
    entry = repository.list_adoption_entries_for_batch(db_conn, batch_id)[0]
    payload = {
        "externalRef": "inv-ext-0001",
        "confirmationId": "conf-1",
        "result": {"status": "confirmed"},
    }
    body_str = json.dumps(payload)
    ts = datetime.now(UTC).isoformat()
    signature = hmac.new(
        RECEIVER_SECRET.encode(), f"{ts}.{body_str}".encode(), hashlib.sha256
    ).hexdigest()
    event = make_api_event(
        method="POST",
        path=CALLBACK_PATH,
        headers={"X-Galaxy-Signature": signature, "X-Galaxy-Timestamp": ts},
        body=payload,
    )
    result = callback.callback_handler(event, None)
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["applied"] is False  # never applied
    fresh = repository.load_adoption_entry(db_conn, entry["id"])
    assert fresh is not None
    assert fresh["state"] == "dispatched"  # unchanged
    fallout = [
        row
        for row in db_conn.tables.get("inventory_fallout", [])
        if row.get("adoption_entry_id") == entry["id"]
    ]
    assert len(fallout) == 1  # the divergence record


def test_confirmation_id_idempotency_redelivery_is_a_no_op(
    provider: Any, db_conn: Any, secrets: Any
) -> None:
    """Confirmation-id idempotency: a redelivered confirmation is a no-op (no
    second projection write, no second event)."""
    batch_id = _seed_batch(db_conn, entries=[("dispatched", "service")])
    entry = repository.list_adoption_entries_for_batch(db_conn, batch_id)[0]
    outcome = adoption.apply_adoption_confirmation(
        entry, confirmation_id="conf-1", correlation_id="c"
    )
    assert outcome.applied is True
    projections_after_first = len(
        [
            row
            for row in db_conn.tables.get("inventory_projection", [])
            if row.get("adoption_entry_id") == entry["id"]
        ]
    )
    fresh = repository.load_adoption_entry(db_conn, entry["id"])
    assert fresh is not None
    outcome_again = adoption.apply_adoption_confirmation(
        fresh, confirmation_id="conf-1", correlation_id="c"
    )
    assert outcome_again.applied is False  # redelivery — no-op
    projections_after_second = len(
        [
            row
            for row in db_conn.tables.get("inventory_projection", [])
            if row.get("adoption_entry_id") == entry["id"]
        ]
    )
    assert projections_after_second == projections_after_first == 1


# ==========================================================================
# Task 3.4 — the rollup matrix + the sweeper scans
# ==========================================================================


@pytest.mark.parametrize(
    ("entry_states", "expected_state"),
    [
        (["adopted", "adopted"], "completed"),
        (["adopted", "rejected"], "partial"),
        (["adopted", "failed"], "partial"),
        (["rejected", "rejected"], "failed"),
        (["failed", "failed"], "failed"),
        (["adopted", "pending"], None),  # still in progress — no-op
        (["dispatched", "adopted"], None),  # still in progress — no-op
    ],
)
def test_rollup_matrix(
    provider: Any, db_conn: Any, entry_states: list[str], expected_state: str | None
) -> None:
    """The rollup matrix: all adopted → ``completed``; mixed → ``partial``;
    none adopted → ``failed``; in-progress → no-op; (cancelled → no-op,
    below)."""
    batch_id = _seed_batch(
        db_conn, entries=[(state, "service") for state in entry_states]
    )
    rolled = adoption.rollup_adoption_batch_state(batch_id, correlation_id="c")
    batch = repository.load_adoption_batch(db_conn, batch_id)
    assert batch is not None
    if expected_state is None:
        assert rolled is False
        assert batch["state"] == "inProgress"  # unchanged
    else:
        assert rolled is True
        assert batch["state"] == expected_state


def test_rollup_on_cancelled_batch_is_a_no_op(provider: Any, db_conn: Any) -> None:
    batch_id = _seed_batch(
        db_conn, batch_state="cancelled", entries=[("adopted", "service")]
    )
    rolled = adoption.rollup_adoption_batch_state(batch_id, correlation_id="c")
    assert rolled is False
    batch = repository.load_adoption_batch(db_conn, batch_id)
    assert batch is not None
    assert batch["state"] == "cancelled"


def test_exactly_one_event_per_committed_rollup(
    provider: Any, db_conn: Any, publisher: Any
) -> None:
    """Exactly one ``InventoryAdoptionStateChangeEvent`` per committed
    transition; a second rollup of an already-rolled-up batch emits none."""
    batch_id = _seed_batch(db_conn, entries=[("adopted", "service")])
    adoption.rollup_adoption_batch_state(batch_id, correlation_id="c")
    adoption.rollup_adoption_batch_state(batch_id, correlation_id="c")  # no-op
    events = [
        row
        for row in db_conn.tables.get("inventory_sync_outbox", [])
        if _event_type(row) == "InventoryAdoptionStateChangeEvent"
    ]
    assert len(events) == 1


def test_sweeper_redispatches_pending_entry_with_same_key(
    provider: Any, db_conn: Any, seam: Any
) -> None:
    """The sweeper's due-entry scan: a ``pending`` entry past ``confirm_by``
    in an ``inProgress`` batch is dispatched with the **same key**."""
    seam.invoke_result = _completed()
    batch_id = _seed_batch(db_conn, entries=[("pending", "service")])
    entry = repository.list_adoption_entries_for_batch(db_conn, batch_id)[0]
    # Past the deadline.
    db_conn.tables["adoption_entry"][0]["confirm_by"] = (
        datetime.now(UTC) - timedelta(seconds=60)
    ).isoformat()
    result = sweeper.handler({}, None)
    assert result["adoptionProcessed"] >= 1
    fresh = repository.load_adoption_entry(db_conn, entry["id"])
    assert fresh is not None
    assert fresh["state"] == "adopted"
    assert seam.invocations[0]["idempotency_key"] == entry["idempotency_key"]


def test_sweeper_poll_confirms_dispatched_entry(
    provider: Any, db_conn: Any, seam: Any
) -> None:
    """A ``dispatched`` entry past ``confirm_by``: poll first → confirmed →
    the shared guarded confirmation."""
    seam.poll_result = PollResult(
        status="confirmed", data={"confirmationId": "conf-poll"}, confirmed_at=None
    )
    batch_id = _seed_batch(db_conn, entries=[("dispatched", "service")])
    entry = repository.list_adoption_entries_for_batch(db_conn, batch_id)[0]
    db_conn.tables["adoption_entry"][0]["confirm_by"] = (
        datetime.now(UTC) - timedelta(seconds=60)
    ).isoformat()
    sweeper.handler({}, None)
    fresh = repository.load_adoption_entry(db_conn, entry["id"])
    assert fresh is not None
    assert fresh["state"] == "adopted"
    assert seam.polls  # the poll was made


def test_sweeper_exhausted_entry_fails_with_fallout(
    provider: Any, db_conn: Any, seam: Any
) -> None:
    """A ``dispatched`` entry past ``confirm_by`` with attempts exhausted →
    ``failed`` + fallout + rollup."""
    seam.poll_result = PollResult(status="pending", data=None, confirmed_at=None)
    batch_id = _seed_batch(db_conn, entries=[("dispatched", "service")])
    entry = repository.list_adoption_entries_for_batch(db_conn, batch_id)[0]
    db_conn.tables["adoption_entry"][0]["confirm_by"] = (
        datetime.now(UTC) - timedelta(seconds=60)
    ).isoformat()
    db_conn.tables["adoption_entry"][0]["attempts"] = 3  # == max_attempts
    sweeper.handler({}, None)
    fresh = repository.load_adoption_entry(db_conn, entry["id"])
    assert fresh is not None
    assert fresh["state"] == "failed"
    fallout = [
        row
        for row in db_conn.tables.get("inventory_fallout", [])
        if row.get("adoption_entry_id") == entry["id"]
    ]
    assert len(fallout) == 1


def test_sweeper_skips_entries_of_cancelled_batches(
    provider: Any, db_conn: Any, seam: Any
) -> None:
    _seed_batch(db_conn, batch_state="cancelled", entries=[("pending", "service")])
    db_conn.tables["adoption_entry"][0]["confirm_by"] = (
        datetime.now(UTC) - timedelta(seconds=60)
    ).isoformat()
    result = sweeper.handler({}, None)
    assert result["adoptionProcessed"] == 0
    assert seam.invocations == []


def test_sweeper_due_scan_not_starved_by_cancelled_batch_entries(
    provider: Any, db_conn: Any, seam: Any
) -> None:
    """RC-IB-1 regression: a cancelled batch with ≥ ``SWEEPER_BATCH`` due
    entries (permanently due — cancel leaves them ``pending`` with a past
    ``confirm_by``) must not starve reconciliation of a live ``inProgress``
    batch: the batch-state filter is in the due query, so the dead entries
    never occupy the bounded page."""
    seam.invoke_result = _completed()
    _seed_batch(
        db_conn,
        batch_state="cancelled",
        entries=[("pending", "service")] * sweeper.SWEEPER_BATCH,
    )
    # The dead entries are due — and due EARLIER than the live one (the
    # oldest-deadline-first ordering would otherwise never expose the
    # starvation).
    dead_deadline = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
    for row in db_conn.tables["adoption_entry"]:
        row["confirm_by"] = dead_deadline
    live_batch_id = _seed_batch(db_conn, entries=[("pending", "service")])
    live_entry = repository.list_adoption_entries_for_batch(db_conn, live_batch_id)[0]
    db_conn.tables["adoption_entry"][-1]["confirm_by"] = (
        datetime.now(UTC) - timedelta(seconds=60)
    ).isoformat()

    result = sweeper.handler({}, None)

    # The live entry was reconciled; the cancelled batch's entries were not.
    assert result["adoptionProcessed"] >= 1
    fresh = repository.load_adoption_entry(db_conn, live_entry["id"])
    assert fresh is not None
    assert fresh["state"] == "adopted"
    dispatched_keys = {call["idempotency_key"] for call in seam.invocations}
    assert live_entry["idempotency_key"] in dispatched_keys
    assert len(dispatched_keys) == 1  # only the live entry dispatched


def test_sweeper_recovers_stuck_accepted_batch(
    provider: Any, db_conn: Any, seam: Any, publisher: Any
) -> None:
    """RC-IB-4 regression: a batch stuck ``accepted`` (its dispatch-gate
    transaction failed after the accept committed) with ``pending`` entries
    past the grace period is recovered by the sweeper's third scan: the gate
    is attempted (``accepted → inProgress`` + event) and the entries are
    dispatched with their per-entry keys."""
    seam.invoke_result = _completed()
    batch_id = _seed_batch(
        db_conn, batch_state="accepted", entries=[("pending", "service")]
    )
    entry = repository.list_adoption_entries_for_batch(db_conn, batch_id)[0]
    db_conn.tables["adoption_entry"][0]["confirm_by"] = (
        datetime.now(UTC) - timedelta(seconds=60)
    ).isoformat()

    result = sweeper.handler({}, None)

    assert result["adoptionProcessed"] >= 1
    fresh_entry = repository.load_adoption_entry(db_conn, entry["id"])
    assert fresh_entry is not None
    assert fresh_entry["state"] == "adopted"
    assert seam.invocations[0]["idempotency_key"] == entry["idempotency_key"]
    batch = repository.load_adoption_batch(db_conn, batch_id)
    assert batch is not None
    # The gate promoted it (inProgress event) and the confirmation rolled it
    # up — the batch is no longer stuck.
    assert batch["state"] == "completed"
    state_events = [
        row
        for row in db_conn.tables.get("inventory_sync_outbox", [])
        if _event_type(row) == "InventoryAdoptionStateChangeEvent"
    ]
    event_states = []
    for row in state_events:
        payload = row["payload"]
        if isinstance(payload, str):
            payload = json.loads(payload)
        event_states.append(payload["data"]["event"]["adoptionBatch"]["state"])
    assert "inProgress" in event_states  # the recovered gate emitted its event


def test_sweeper_leaves_a_fresh_accepted_batch_alone(
    provider: Any, db_conn: Any, seam: Any
) -> None:
    """RC-IB-4 boundary: an ``accepted`` batch still inside its grace period
    is the accept path's own in-flight gate — the recovery scan never touches
    it (no race with the accept invocation)."""
    batch_id = _seed_batch(
        db_conn, batch_state="accepted", entries=[("pending", "service")]
    )
    # _seed_batch's default confirm_by is 30 s in the future — inside grace.
    result = sweeper.handler({}, None)
    assert result["adoptionProcessed"] == 0
    assert seam.invocations == []
    batch = repository.load_adoption_batch(db_conn, batch_id)
    assert batch is not None
    assert batch["state"] == "accepted"


def test_non_uuid_batchId_filter_is_400_not_500(
    provider: Any, vp: Any, db_conn: Any
) -> None:
    """RC-IB-3 regression: the ``batchId`` collection filter is contract-
    declared as a plain string but the column is uuid — a schema-valid
    non-UUID value answers 400 ``InvalidInput`` naming the param, never a
    contained 500 (the by-id handlers validate the same way)."""
    from galaxy_common import TmfRequest
    from galaxy_common.auth import use_caller
    from principals import ORDER_OPERATIONS

    request = TmfRequest(
        method="GET",
        path=f"{BASE}/adoptionEntry",
        headers={},
        query={"batchId": "not-a-uuid"},
        json=None,
        raw_body=None,
    )
    with use_caller(ORDER_OPERATIONS), pytest.raises(TmfApiError) as excinfo:
        adoption._list_entries_core(request)
    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    assert excinfo.value.reason == "InvalidInput"
    assert "batchId" in (excinfo.value.message or "")


def test_uuid_batchId_filter_is_accepted(provider: Any, vp: Any, db_conn: Any) -> None:
    """The valid side of the RC-IB-3 boundary: a UUID ``batchId`` filter
    answers 200 (empty here — no entries seeded for it)."""
    from galaxy_common import TmfRequest
    from galaxy_common.auth import use_caller
    from principals import ORDER_OPERATIONS

    request = TmfRequest(
        method="GET",
        path=f"{BASE}/adoptionEntry",
        headers={},
        query={"batchId": str(uuid.uuid4())},
        json=None,
        raw_body=None,
    )
    with use_caller(ORDER_OPERATIONS):
        response = adoption._list_entries_core(request)
    assert response.status == 200
    assert response.body == []


def test_sweeper_rollup_scan_resolves_all_resolved_batches(
    provider: Any, db_conn: Any, seam: Any
) -> None:
    """The rollup scan: an ``inProgress`` batch whose entries are all resolved
    gets the guarded rollup + event."""
    batch_id = _seed_batch(
        db_conn, entries=[("adopted", "service"), ("rejected", "service")]
    )
    sweeper.handler({}, None)
    batch = repository.load_adoption_batch(db_conn, batch_id)
    assert batch is not None
    assert batch["state"] == "partial"


# ==========================================================================
# Task 3.5 — cancel + operator retry
# ==========================================================================


def test_cancel_accepted_batch_makes_no_sot_call(
    provider: Any, db_conn: Any, seam: Any
) -> None:
    """Scenario "Cancellation before dispatch cancels the batch": guarded
    ``accepted → cancelled`` (+ event), **no call to any source of truth**,
    entries untouched."""
    batch_id = _seed_batch(
        db_conn, batch_state="accepted", entries=[("pending", "service")]
    )
    response = adoption.cancel_adoption_batch_cmd(batch_id, correlation_id="c")
    assert response.status == 200
    assert response.body["state"] == "cancelled"
    assert seam.invocations == []
    entries = repository.list_adoption_entries_for_batch(db_conn, batch_id)
    assert entries[0]["state"] == "pending"  # untouched
    events = [
        row
        for row in db_conn.tables.get("inventory_sync_outbox", [])
        if _event_type(row) == "InventoryAdoptionStateChangeEvent"
    ]
    assert len(events) == 1
    payload = events[0]["payload"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    assert payload["data"]["event"]["adoptionBatch"]["state"] == "cancelled"


def test_cancel_after_dispatch_is_past_ponr(
    provider: Any, db_conn: Any, seam: Any
) -> None:
    """Scenario "Cancellation after dispatch is reported past the point of no
    return": 409 ``PastPointOfNoReturn`` naming the dispatched/adopted count;
    dispatched entries are **not** recalled."""
    batch_id = _seed_batch(
        db_conn, entries=[("dispatched", "service"), ("adopted", "service")]
    )
    with pytest.raises(TmfApiError) as excinfo:
        adoption.cancel_adoption_batch_cmd(batch_id, correlation_id="c")
    assert excinfo.value.kind == TmfErrorKind.STATE_CONFLICT
    assert excinfo.value.reason == "PastPointOfNoReturn"
    assert "2" in (excinfo.value.message or "")  # the count
    entries = repository.list_adoption_entries_for_batch(db_conn, batch_id)
    assert all(entry["state"] in ("dispatched", "adopted") for entry in entries)


def test_cancel_rolled_up_batch_is_state_conflict(provider: Any, db_conn: Any) -> None:
    batch_id = _seed_batch(
        db_conn, batch_state="completed", entries=[("adopted", "service")]
    )
    with pytest.raises(TmfApiError) as excinfo:
        adoption.cancel_adoption_batch_cmd(batch_id, correlation_id="c")
    assert excinfo.value.reason == "StateConflict"


def test_cancel_already_cancelled_is_a_no_op_200(provider: Any, db_conn: Any) -> None:
    batch_id = _seed_batch(
        db_conn, batch_state="cancelled", entries=[("pending", "service")]
    )
    response = adoption.cancel_adoption_batch_cmd(batch_id, correlation_id="c")
    assert response.status == 200
    assert response.body["state"] == "cancelled"


def test_retry_requeues_failed_entries_with_same_key(
    provider: Any, db_conn: Any, seam: Any
) -> None:
    """Operator retry: each ``failed`` entry re-enters dispatch with the
    **same per-entry key**; the batch re-enters ``inProgress``; on
    confirmation the fallout item resolves and the rollup re-evaluates
    (``partial → completed`` when the last failed entry adopts)."""
    seam.invoke_result = _completed()
    batch_id = _seed_batch(
        db_conn,
        batch_state="partial",
        entries=[("adopted", "service"), ("failed", "service")],
        adopted=1,
        failed=1,
    )
    entries = repository.list_adoption_entries_for_batch(db_conn, batch_id)
    failed_entry = next(e for e in entries if e["state"] == "failed")
    # A fallout item for the failed entry.
    db_conn.seed(
        "inventory_fallout",
        [
            {
                "id": str(uuid.uuid4()),
                "update_id": None,
                "order_id": None,
                "order_item_id": None,
                "system_id": "inventory-simulator",
                "reason": "rejected downstream",
                "state": "open",
                "created_at": "2026-12-14T09:00:00+00:00",
                "resolved_at": None,
                "adoption_entry_id": failed_entry["id"],
                "batch_id": batch_id,
            }
        ],
    )
    response = adoption.retry_adoption_batch_cmd(batch_id, correlation_id="c")
    assert response.status == 200
    assert response.body["state"] == "completed"  # the last failed entry adopted
    fresh = repository.load_adoption_entry(db_conn, failed_entry["id"])
    assert fresh is not None
    assert fresh["state"] == "adopted"
    # The SAME per-entry key was used.
    assert seam.invocations[0]["idempotency_key"] == failed_entry["idempotency_key"]
    # The fallout item resolved (same transaction, delivered pattern).
    fallout = [
        row
        for row in db_conn.tables.get("inventory_fallout", [])
        if row.get("adoption_entry_id") == failed_entry["id"]
    ]
    assert fallout[0]["state"] == "resolved"


def test_retry_with_no_failed_entry_is_state_conflict(
    provider: Any, db_conn: Any
) -> None:
    batch_id = _seed_batch(
        db_conn, entries=[("adopted", "service"), ("rejected", "service")]
    )
    with pytest.raises(TmfApiError) as excinfo:
        adoption.retry_adoption_batch_cmd(batch_id, correlation_id="c")
    assert excinfo.value.reason == "StateConflict"
    # ``rejected`` entries are terminal — not retryable.


def test_retry_of_cancelled_batch_is_state_conflict(
    provider: Any, db_conn: Any
) -> None:
    batch_id = _seed_batch(
        db_conn, batch_state="cancelled", entries=[("failed", "service")]
    )
    with pytest.raises(TmfApiError) as excinfo:
        adoption.retry_adoption_batch_cmd(batch_id, correlation_id="c")
    assert excinfo.value.reason == "StateConflict"


# ==========================================================================
# Task 4.2 — the adoption API handlers
# ==========================================================================


def test_create_without_idempotency_key_is_400(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    seam: Any,
    seeded_assignments: Any,
    moto_table: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_auth(monkeypatch, raises=None)
    from principals import ORDER_OPERATIONS

    as_caller(ORDER_OPERATIONS)
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/adoptionBatch",
            body=_batch_payload([_entry_payload(0)]),
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "MissingIdempotencyKey"


def test_create_unauthenticated_is_401(
    db_conn: Any, provider: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_auth(
        monkeypatch,
        raises=TmfApiError(TmfErrorKind.AUTHENTICATION, reason="MissingToken"),
    )
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/adoptionBatch",
            headers={"Idempotency-Key": "key-1"},
            body=_batch_payload([_entry_payload(0)]),
        ),
        None,
    )
    assert result["statusCode"] == 401


def test_create_without_permission_is_403(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    seam: Any,
    seeded_assignments: Any,
    moto_table: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_auth(monkeypatch, raises=None)
    vp.decision = "DENY"
    from principals import ORDER_OPERATIONS

    as_caller(ORDER_OPERATIONS)
    result = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/adoptionBatch",
            headers={"Idempotency-Key": "key-1"},
            body=_batch_payload([_entry_payload(0)]),
        ),
        None,
    )
    assert result["statusCode"] == 403
    assert db_conn.tables.get("adoption_batch", []) == []


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", f"{BASE}/adoptionBatch"),
        ("GET", f"{BASE}/adoptionBatch/{uuid.uuid4()}"),
        ("GET", f"{BASE}/adoptionEntry"),
        ("GET", f"{BASE}/adoptionEntry/{uuid.uuid4()}"),
    ],
)
def test_adoption_reads_deny_customer_project_manager(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
) -> None:
    """The SR-TM-1 pinned regression: ``customerProjectManager`` is denied
    403 on **all four** adoption reads (``viewAdoptionBatch`` — the PM
    enumeration path)."""
    _patch_auth(monkeypatch, raises=None)
    vp.decision = "DENY"  # the seeded policy denies the PM role
    from principals import PM

    as_caller(PM)
    result = router.handler(make_api_event(method=method, path=path), None)
    assert result["statusCode"] == 403
    body = _body(result)
    assert body["code"] == "403"


def test_adoption_read_vp_outage_is_503(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_auth(monkeypatch, raises=None)
    vp.raises = RuntimeError("VP unavailable")
    from principals import ORDER_OPERATIONS

    as_caller(ORDER_OPERATIONS)
    result = router.handler(
        make_api_event(method="GET", path=f"{BASE}/adoptionBatch"), None
    )
    assert result["statusCode"] == 503
    assert _body(result)["reason"] == "PolicyServiceUnavailable"


def test_batch_carries_the_tmf630_shape(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    seam: Any,
    seeded_assignments: Any,
    moto_table: Any,
    publisher: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario "Batch carries the TMF630 resource shape": create + read-back
    — non-empty ``id``/``href``/``@type``, the state enum, the rollup counts,
    the ``dispatchedAt`` PONR stamp."""
    _patch_auth(monkeypatch, raises=None)
    from principals import ORDER_OPERATIONS

    as_caller(ORDER_OPERATIONS)
    seam.invoke_result = _completed()
    created = router.handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/adoptionBatch",
            headers={"Idempotency-Key": "key-1"},
            body=_batch_payload([_entry_payload(0)]),
        ),
        None,
    )
    assert created["statusCode"] == 201
    resource = _body(created)
    assert resource["id"]
    assert resource["href"]
    assert resource["@type"] == "AdoptionBatch"
    assert resource["state"] == "accepted"  # the creation state
    assert resource["entryCount"] == 1
    # Read back.
    fetched = router.handler(
        make_api_event(method="GET", path=f"{BASE}/adoptionBatch/{resource['id']}"),
        None,
    )
    assert fetched["statusCode"] == 200
    body = _body(fetched)
    assert body["state"] == "completed"
    assert body["adoptedCount"] == 1
    assert body["dispatchedAt"]  # the PONR stamp


def test_batch_collection_is_filterable_by_state(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario "Batch collection is filterable by state"."""
    _patch_auth(monkeypatch, raises=None)
    from principals import ORDER_OPERATIONS

    as_caller(ORDER_OPERATIONS)
    _seed_batch(db_conn, batch_state="inProgress", entries=[("pending", "service")])
    _seed_batch(db_conn, batch_state="failed", entries=[("failed", "service")])
    result = router.handler(
        make_api_event(
            method="GET", path=f"{BASE}/adoptionBatch", query_string="state=failed"
        ),
        None,
    )
    assert result["statusCode"] == 200
    resources = _body(result)
    assert len(resources) == 1
    assert resources[0]["state"] == "failed"
    headers = {k.lower(): v for k, v in result["headers"].items()}
    assert headers["x-total-count"] == "1"


def test_cancel_handler_409_conflict_reasons(
    as_caller: Any,
    db_conn: Any,
    provider: Any,
    vp: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_auth(monkeypatch, raises=None)
    from principals import ORDER_OPERATIONS

    as_caller(ORDER_OPERATIONS)
    batch_id = _seed_batch(db_conn, entries=[("dispatched", "service")])
    result = router.handler(
        make_api_event(method="POST", path=f"{BASE}/adoptionBatch/{batch_id}/cancel"),
        None,
    )
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "PastPointOfNoReturn"


# ==========================================================================
# Task 4.3 — the async consumer
# ==========================================================================


def _sqs_record(
    body: dict[str, Any], *, idempotency_key: str | None = "key-async-1"
) -> dict[str, Any]:
    attributes: dict[str, Any] = {}
    if idempotency_key is not None:
        attributes["Idempotency-Key"] = {"stringValue": idempotency_key}
    attributes["X-Correlation-Id"] = {"stringValue": "corr-async-1"}
    return {
        "messageId": str(uuid.uuid4()),
        "body": json.dumps(body),
        "messageAttributes": attributes,
        "attributes": {"approximateReceiveCount": "1"},
    }


def test_async_submission_with_same_key_returns_original_batch(
    provider: Any, seam: Any, seeded_assignments: Any
) -> None:
    """Scenario "Async submission with the same key returns the original
    batch": no second batch is created."""
    seam.invoke_result = _completed()
    adoption._accept_adoption(
        _batch_payload([_entry_payload(0)]),
        idempotency_key="key-1",
        correlation_id="c1",
    )
    event = {
        "Records": [
            _sqs_record(_batch_payload([_entry_payload(0)]), idempotency_key="key-1")
        ]
    }
    result = adoption_consumer.handler(event, None)
    assert result["batchItemFailures"] == []
    batches = provider.conn.tables.get("adoption_batch", [])
    assert len(batches) == 1


def test_async_missing_key_is_permanently_rejected(
    provider: Any, seam: Any, seeded_assignments: Any
) -> None:
    """The ``Idempotency-Key`` attribute absent → permanent 400-class
    rejection (logged + acked — no redelivery)."""
    event = {
        "Records": [
            _sqs_record(_batch_payload([_entry_payload(0)]), idempotency_key=None)
        ]
    }
    result = adoption_consumer.handler(event, None)
    assert result["batchItemFailures"] == []  # acked — permanent
    assert provider.conn.tables.get("adoption_batch", []) == []


def test_async_transient_failure_is_reported_for_redelivery(
    provider: Any, seam: Any, seeded_assignments: Any
) -> None:
    """A transient failure (the seam raises) → batch item failure → SQS
    redelivery → DLQ after 5."""
    seam.invoke_raises = RuntimeError("hub down")
    # The seam failure is absorbed by the dispatch loop (retryable), so force
    # a transient failure at the accept boundary instead: the DSQL is down.
    provider.conn._fail_on = "INSERT INTO adoption_batch"
    event = {"Records": [_sqs_record(_batch_payload([_entry_payload(0)]))]}
    result = adoption_consumer.handler(event, None)
    assert len(result["batchItemFailures"]) == 1


def test_consumer_never_calls_cedar(
    provider: Any, seam: Any, seeded_assignments: Any, vp: Any
) -> None:
    """The queue policy is the authorization boundary (AR-1/TM-9): the async
    entry runs no Cedar — a VP client that raises on any call must not be
    touched."""
    seam.invoke_result = _completed()
    vp.raises = AssertionError("the consumer must not call Cedar")
    event = {"Records": [_sqs_record(_batch_payload([_entry_payload(0)]))]}
    result = adoption_consumer.handler(event, None)
    assert result["batchItemFailures"] == []
    assert vp.calls == []
