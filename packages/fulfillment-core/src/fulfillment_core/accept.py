"""The accept pipeline in the pinned gate order (design §3 — task 4.3).

The ``X-Api-Key`` check is the router's; everything from validation to 201
lives here:

1. ``X-Api-Key`` verify → vendor 401 (no record, no state) — **the router**;
2. parse + closed-schema validation → vendor 400 naming the field, **no work
   item created**; a ``rejected`` record is written;
3. ``workType`` lookup in ``WORKTYPE#`` → unknown: vendor 400 naming
   ``workType``; ``relatedWorkRef`` (when present) must resolve (same
   ``orderItemRef``) → unknown: vendor 400 naming ``relatedWorkRef``;
   terminate/amend with no prior work are still **accepted** (PONR is
   orchestration behavior);
4. increment ``callCounter``; evaluate the ``failureRate`` overlay → 503
   (retryable; key **not** consumed; a ``rejected`` record is written);
5. scenario gate: ``fail-first-succeeds-on-retry`` ⇒ the ``FAILSEEN#`` rule;
6. compute the deterministic outcome plan under the **current** config
   (scenario/seed/delay captured at accept);
7. the §2-guard-1 ``TransactWriteItems`` (work + record + index +
   idempotency + counter) — commits **before** any hold;
8. fast-lane enqueue when ``0 < callbackDueAt - now <= 900 s`` (failure
   absorbed — the backstop is the guarantee);
9. ``timeout`` scenario ⇒ hold ``timeoutHoldMs``; then answer **201** with
   the work or the ``IDEM#`` replay of it (no hold on the replay path).

A duplicate with the same key returns the **original** result; a **failed**
accept does not consume its key (no ``IDEM#`` write on any rejection path).
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass
from typing import Any

from botocore.exceptions import ClientError
from pydantic import ValidationError

from fulfillment_core import deps
from fulfillment_core.errors import VendorApiError
from fulfillment_core.materialize import materialize
from fulfillment_core.models import WorkRequest
from fulfillment_core.plan import (
    SCENARIO_FAIL_FIRST,
    SCENARIO_TIMEOUT,
    OutcomePlan,
    compute_plan,
)
from fulfillment_core.profile import VendorProfile, WorkTypeDef
from fulfillment_core.rng import rejection_record_id, work_id
from fulfillment_core.scenario import (
    SCENARIO_PARAMETERS,
    fail_first_decision,
    failure_rate_hit,
)
from fulfillment_core.store import (
    FulfillmentStore,
    epoch_ms_now,
    idem_key,
    padded_ms,
    record_key,
    to_iso,
    ttl_seconds,
    work_index_key,
    work_key,
)

__all__ = [
    "FAST_LANE_MAX_DELAY_S",
    "AcceptOutcome",
    "accept_work",
    "cancel_work_order",
    "work_resource",
]

_logger = logging.getLogger(__name__)

#: The SQS delayed-message ceiling (design §5 — the fast lane's bound is the
#: service limit, 0–900 s).
FAST_LANE_MAX_DELAY_S = 900


@dataclass(frozen=True)
class AcceptOutcome:
    """The pipeline's answer: ``(status, body)``."""

    status: int
    body: dict[str, Any]


def work_resource(
    profile: VendorProfile, work: dict[str, Any], now_ms: int
) -> dict[str, Any]:
    """The vendor work resource (the data API's response, the callback body
    and the hub's poll response — one shape, design §5).

    ``error`` is present when the materialized status is ``failed`` (the
    in-flight failure carried **on the work resource**, never as an API
    rejection — design §17).

    ``parameters`` serializes as ``{}`` when the request carried none (the
    contract declares it ``type: object``, non-nullable — TEST-FS-1): a
    schema-valid request (``parameters`` optional) always yields a
    schema-valid response."""
    status = materialize(work, now_ms)
    resource: dict[str, Any] = {
        profile.external_ref_field: work["workId"],
        "status": status,
        "workType": work["workType"],
        "orderItemRef": work["orderItemRef"],
        "siteRef": work["siteRef"],
        "relatedWorkRef": work.get("relatedWorkRef"),
        "parameters": work.get("parameters") or {},
        "correlationId": work.get("correlationId"),
        "error": None,
        "createdAt": to_iso(int(work["acceptedAt"])),
        "updatedAt": to_iso(int(work.get("updatedAt") or work["acceptedAt"])),
    }
    if status == "failed":
        plan = work.get("outcomePlan") or {}
        error = plan.get("outcomeError")
        if error:
            resource["error"] = {"code": error["code"], "reason": error["reason"]}
    return resource


def _replay_body(idem_item: dict[str, Any]) -> dict[str, Any]:
    """The stored original response (a JSON string — nulls survive the
    DynamoDB round-trip)."""
    raw = idem_item.get("responseBody")
    if isinstance(raw, str):
        import json as _json

        parsed: dict[str, Any] = _json.loads(raw)
        return parsed
    return dict(raw) if raw else {}


def _field_error(exc: ValidationError) -> str:
    """Name the offending field (the vendor 400's ``reason``)."""
    first = exc.errors()[0]
    loc = first.get("loc") or ()
    name = str(loc[-1]) if loc else "body"
    if first.get("type") == "missing":
        return f"{name} is required"
    if first.get("type") == "extra_forbidden":
        return f"unknown field: {name}"
    return f"{name} is invalid"


def _write_rejected_record(
    store: FulfillmentStore,
    *,
    seed: str,
    scenario: str,
    idempotency_key: str,
    call_counter: int,
    body: dict[str, Any],
    work_type: str | None,
    now_ms: int,
) -> None:
    """The ``rejected`` record for a call refused before a work item was
    created (deterministic id — replays record the same rejection pattern)."""
    record_id = rejection_record_id(seed, scenario, idempotency_key, call_counter)
    store.put_record(
        {
            **record_key(record_id),
            "recordId": record_id,
            "kind": "activate",
            "workRef": None,
            "workType": work_type,
            "orderItemRef": str(body.get("orderItemRef") or ""),
            "siteRef": str(body.get("siteRef") or ""),
            "scenario": scenario,
            "status": "rejected",
            "idempotencyKey": idempotency_key,
            "callbackDelivery": None,
            "createdAt": now_ms,
            "updatedAt": now_ms,
            "createdAtIso": to_iso(now_ms),
            "updatedAtIso": to_iso(now_ms),
            "GSI1PK": "RECORDS",
            "GSI1SK": f"{padded_ms(now_ms)}#{record_id}",
            "ttl": ttl_seconds(now_ms),
        }
    )


def accept_work(
    profile: VendorProfile,
    store: FulfillmentStore,
    *,
    body: dict[str, Any],
    idempotency_key: str,
    correlation_id: str | None,
    config: dict[str, Any],
    now_ms: int | None = None,
) -> AcceptOutcome:
    """Run the pinned accept pipeline; return ``(status, body)``.

    Raises :class:`VendorApiError` for every vendor-surface rejection (the
    router maps it to ``{error: {code, reason}}``).
    """
    now = now_ms if now_ms is not None else epoch_ms_now()
    seed = str(config.get("seed") or "")
    scenario = str(config.get("scenario") or "")
    failure_rate = float(config.get("failureRate") or 0)
    callback_delay_ms = int(config.get("callbackDelayMs") or 0)
    timeout_hold_ms = int(config.get("timeoutHoldMs") or 0)
    latency_ms = int(config.get("latencyMs") or 0)

    # -- gate 2: closed-schema validation (no work item on failure) ----------
    try:
        request = WorkRequest.model_validate(body)
    except ValidationError as exc:
        _write_rejected_record(
            store,
            seed=seed,
            scenario=scenario,
            idempotency_key=idempotency_key,
            call_counter=int(config.get("callCounter") or 0),
            body=body,
            work_type=body.get("workType")
            if isinstance(body.get("workType"), str)
            else None,
            now_ms=now,
        )
        raise VendorApiError.invalid_request(_field_error(exc)) from None

    # -- gate 3: workType / relatedWorkRef resolution -------------------------
    definition = store.get_worktype(request.workType)
    if definition is None:
        _write_rejected_record(
            store,
            seed=seed,
            scenario=scenario,
            idempotency_key=idempotency_key,
            call_counter=int(config.get("callCounter") or 0),
            body=body,
            work_type=request.workType,
            now_ms=now,
        )
        raise VendorApiError.invalid_request(f"workType is unknown: {request.workType}")
    if request.relatedWorkRef:
        related = store.get_work(request.relatedWorkRef)
        if related is None or related.get("orderItemRef") != request.orderItemRef:
            _write_rejected_record(
                store,
                seed=seed,
                scenario=scenario,
                idempotency_key=idempotency_key,
                call_counter=int(config.get("callCounter") or 0),
                body=body,
                work_type=request.workType,
                now_ms=now,
            )
            raise VendorApiError.invalid_request(
                f"relatedWorkRef is unknown: {request.relatedWorkRef}"
            )

    # -- IDEM# replay (the duplicate path — no hold, no second work) ----------
    existing = store.get_idem(idempotency_key)
    if existing is not None:
        if existing.get("operation") != "accept":
            raise VendorApiError.invalid_request(
                "Idempotency-Key is already used for a different operation"
            )
        return AcceptOutcome(
            int(existing.get("responseStatus") or 201),
            _replay_body(existing),
        )

    # -- gate 4: callCounter increment + failureRate overlay ------------------
    call_counter = store.increment_call_counter()
    if failure_rate_hit(seed, scenario, call_counter, failure_rate):
        _write_rejected_record(
            store,
            seed=seed,
            scenario=scenario,
            idempotency_key=idempotency_key,
            call_counter=call_counter,
            body=body,
            work_type=request.workType,
            now_ms=now,
        )
        raise VendorApiError.unavailable()

    # -- gate 5: the scenario gate (fail-first FAILSEEN rule) -----------------
    if scenario == SCENARIO_FAIL_FIRST:
        decision = fail_first_decision(
            idem_hit=False,
            failseen_hit=store.get_failseen(idempotency_key) is not None,
        )
        if decision == "reject-first":
            store.put_failseen(idempotency_key, scenario, now)
            _write_rejected_record(
                store,
                seed=seed,
                scenario=scenario,
                idempotency_key=idempotency_key,
                call_counter=call_counter,
                body=body,
                work_type=request.workType,
                now_ms=now,
            )
            raise VendorApiError.unavailable()

    # -- gate 6: the deterministic outcome plan under the current config ------
    wid = work_id(
        profile.id_prefix,
        seed,
        request.orderItemRef,
        request.siteRef,
        request.workType,
        idempotency_key,
    )
    parameters = dict(SCENARIO_PARAMETERS.get(scenario) or {})
    plan = compute_plan(
        profile,
        _as_work_type_def(definition),
        scenario=scenario,
        seed=seed,
        site_ref=request.siteRef,
        work_id=wid,
        accepted_at_ms=now,
        callback_delay_ms=callback_delay_ms,
        partial_failure_threshold=float(
            str(parameters.get("partialFailureThreshold", 0.5))
        ),
        fail_after_offset_ms=int(str(parameters.get("failAfterOffsetMs", 2000))),
    )

    # -- the 201 body (computed before the transaction — the IDEM# record
    #    stores the exact original response) ----------------------------------
    response_body = work_resource(
        profile,
        _work_item(wid, request, plan, correlation_id, idempotency_key, now),
        now,
    )

    # -- gate 7: the accept transaction (guard 1) ------------------------------
    idem_item = {
        **idem_key(idempotency_key),
        "operation": "accept",
        "workId": wid,
        "responseStatus": 201,
        # The exact original response — stored as a JSON string so the nulls
        # survive the DynamoDB round-trip (the replay is byte-identical).
        "responseBody": json.dumps(response_body),
        "createdAt": now,
        "ttl": ttl_seconds(now),
    }
    try:
        store.transact_accept(
            work_item=_work_item(
                wid, request, plan, correlation_id, idempotency_key, now
            ),
            record_item=_record_item(
                wid, request, plan, scenario, idempotency_key, now
            ),
            index_item={
                **work_index_key(request.orderItemRef, wid),
                "workId": wid,
                "workType": request.workType,
                "acceptedAt": now,
                "ttl": ttl_seconds(now),
            },
            idem_item=idem_item,
        )
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        # The transaction's conditional-put failure surfaces as
        # TransactionCanceledException (CancellationReasons carry the
        # ConditionalCheckFailed); a single-item put surfaces the latter.
        if code not in (
            "ConditionalCheckFailedException",
            "TransactionCanceledException",
        ):
            raise
        # The losing concurrent same-key accept: re-read IDEM# and replay the
        # stored original response (design §2 guard 1, D4).
        winner = store.get_idem(idempotency_key)
        if winner is not None and winner.get("operation") == "accept":
            return AcceptOutcome(
                int(winner.get("responseStatus") or 201),
                _replay_body(winner),
            )
        raise VendorApiError.unavailable() from None

    # -- gate 8: the fast-lane enqueue (failure absorbed) ----------------------
    _enqueue_fast_lane(wid, plan.callback_due_at_ms, now)

    # -- gate 9: the timeout hold, then 201 ------------------------------------
    if scenario == SCENARIO_TIMEOUT and timeout_hold_ms > 0:
        deps.get_sleeper()(timeout_hold_ms / 1000.0)
    if latency_ms > 0:
        deps.get_sleeper()(latency_ms / 1000.0)
    return AcceptOutcome(201, response_body)


def _work_item(
    wid: str,
    request: WorkRequest,
    plan: OutcomePlan,
    correlation_id: str | None,
    idempotency_key: str,
    now: int,
) -> dict[str, Any]:
    return {
        **work_key(wid),
        "workId": wid,
        "workType": request.workType,
        "orderItemRef": request.orderItemRef,
        "siteRef": request.siteRef,
        "relatedWorkRef": request.relatedWorkRef,
        "parameters": request.parameters,
        "correlationId": correlation_id,
        "idempotencyKey": idempotency_key,
        "acceptedAt": now,
        "outcomePlan": plan.to_item(),
        "callbackState": "scheduled",
        "callbackAttempts": 0,
        "updatedAt": now,
        "GSI2PK": "CALLBACKS",
        "GSI2SK": padded_ms(plan.callback_due_at_ms),
        "ttl": ttl_seconds(now),
    }


def _record_item(
    wid: str,
    request: WorkRequest,
    plan: OutcomePlan,
    scenario: str,
    idempotency_key: str,
    now: int,
) -> dict[str, Any]:
    kind = _kind_for(request.workType)
    return {
        **record_key(wid),
        "recordId": wid,
        "kind": kind,
        "workRef": wid,
        "workType": request.workType,
        "orderItemRef": request.orderItemRef,
        "siteRef": request.siteRef,
        "scenario": scenario,
        "status": "pending",
        "idempotencyKey": idempotency_key,
        "callbackDelivery": {"state": "scheduled", "attempts": 0},
        "createdAt": now,
        "updatedAt": now,
        "createdAtIso": to_iso(now),
        "updatedAtIso": to_iso(now),
        "GSI1PK": "RECORDS",
        "GSI1SK": f"{padded_ms(now)}#{wid}",
        "ttl": ttl_seconds(now),
    }


def _kind_for(work_type: str) -> str:
    for suffix, kind in (
        ("-activation", "activate"),
        ("-termination", "terminate"),
        ("-amend", "amend"),
    ):
        if work_type.endswith(suffix):
            return kind
    return "activate"


def _as_work_type_def(item: dict[str, Any]) -> WorkTypeDef:
    return WorkTypeDef(
        name=str(item["name"]),
        kind=str(item.get("kind") or "activate"),
        service_category=str(item.get("serviceCategory") or ""),
        status_progression=tuple(
            item.get("statusProgression") or ("pending", "completed")
        ),
        step_durations_ms=tuple(
            int(d) for d in (item.get("stepDurationsMs") or [0, 0])
        ),
        description=str(item.get("description") or ""),
    )


def _enqueue_fast_lane(work_id_: str, callback_due_at_ms: int, now_ms: int) -> None:
    """The fast-lane enqueue (design §5): ``DelaySeconds = ceil((due - now)
    / 1000)``, only when ``0 < due - now <= 900 s``; enqueue failure is
    absorbed (logged + metric) — the backstop is the authoritative guarantee,
    the fast lane is pacing."""
    delta_ms = callback_due_at_ms - now_ms
    if not (0 < delta_ms <= FAST_LANE_MAX_DELAY_S * 1000):
        return
    import os

    queue_url = os.environ.get("SIM_CALLBACK_QUEUE_URL", "")
    if not queue_url:
        return
    delay_s = math.ceil(delta_ms / 1000)
    try:
        deps.get_sqs().send_message(
            QueueUrl=queue_url,
            MessageBody=json.dumps({"workId": work_id_}),
            DelaySeconds=delay_s,
        )
    except Exception as exc:  # noqa: BLE001 — absorbed; the backstop covers it
        _logger.warning(
            "fast-lane enqueue failed (the backstop lane is the guarantee)",
            extra={"error_type": type(exc).__name__},
        )


def cancel_work_order(
    profile: VendorProfile,
    store: FulfillmentStore,
    *,
    body: dict[str, Any],
    idempotency_key: str,
    now_ms: int | None = None,
) -> AcceptOutcome:
    """The cancellation pipeline (design §2 guard 4, §1; contract ›
    cancelSimWorkOrder).

    Settled work is a ``409`` **before any write** (the handler materializes
    first); in-flight work moves to ``cancelled`` and its pending callback is
    **suppressed** (the GSI2 keys go — a delayed fast-lane message surfaces
    into a no-op); unknown ref → ``404``; missing ``workOrderId`` → ``400``;
    same-key replay → the original; a concurrent race → one winner, the
    other ``409``. A key reused across operations (accept vs cancellation)
    is a vendor ``400``.
    """
    now = now_ms if now_ms is not None else epoch_ms_now()
    ref_field = profile.external_ref_field  # workOrderId | provisioningJobId
    work_ref = body.get(ref_field) if isinstance(body, dict) else None
    if not isinstance(work_ref, str) or not work_ref:
        raise VendorApiError.invalid_request(f"{ref_field} is required")

    # Cross-operation key reuse → 400; same-operation replay → the original.
    existing = store.get_idem(idempotency_key)
    if existing is not None:
        if existing.get("operation") != "cancel":
            raise VendorApiError.invalid_request(
                "Idempotency-Key is already used for a different operation"
            )
        return AcceptOutcome(
            int(existing.get("responseStatus") or 200),
            _replay_body(existing),
        )

    work = store.get_work(work_ref)
    if work is None:
        raise VendorApiError.not_found(f"Work {work_ref} does not exist")

    # Settled work → 409 naming the current state, BEFORE any write.
    status = materialize(work, now)
    if status in ("completed", "failed", "cancelled"):
        raise VendorApiError.state_conflict(
            f"Work {work_ref} is already {status} — cancellation rejected"
        )

    # The conditional cancel (guard 4): one winner; a lost race re-reads and
    # answers 409 (the work is cancelled).
    if not store.cancel_work(work_ref, now):
        raise VendorApiError.state_conflict(
            f"Work {work_ref} is already cancelled — cancellation rejected"
        )

    cancelled_work = store.get_work(work_ref) or work
    response_body = work_resource(profile, cancelled_work, now)

    # The #cancel record (NRM <chargeId>#stop precedent) + the original
    # record's status refresh + the idempotency record.
    record_id = f"{work_ref}#cancel"
    store.put_record(
        {
            **record_key(record_id),
            "recordId": record_id,
            "kind": "cancel",
            "workRef": work_ref,
            "workType": work.get("workType"),
            "orderItemRef": work.get("orderItemRef"),
            "siteRef": work.get("siteRef"),
            "scenario": str((store.get_config() or {}).get("scenario") or ""),
            "status": "cancelled",
            "idempotencyKey": idempotency_key,
            "callbackDelivery": None,
            "createdAt": now,
            "updatedAt": now,
            "createdAtIso": to_iso(now),
            "updatedAtIso": to_iso(now),
            "GSI1PK": "RECORDS",
            "GSI1SK": f"{padded_ms(now)}#{record_id}",
            "ttl": ttl_seconds(now),
        }
    )
    store.update_record(
        work_ref, {"status": "cancelled", "updatedAt": now, "updatedAtIso": to_iso(now)}
    )
    store.put_idem(
        {
            **idem_key(idempotency_key),
            "operation": "cancel",
            "workOrderId": work_ref,
            "responseStatus": 200,
            "responseBody": json.dumps(response_body),
            "createdAt": now,
            "ttl": ttl_seconds(now),
        }
    )
    return AcceptOutcome(200, response_body)
