"""The operations surface (task 4.4) — the failed-delivery worklist, the
audited resend, the unresolved-resolution diagnosis and the on-demand sweep
trigger (design › Handlers; threat-model TM-4 family).

All four routes carry the ``operateNotifications`` Cedar decision (order-
operations; admins pass) — **fail closed** (503 ``PolicyServiceUnavailable``
on policy outage, never 403, never open).

- ``GET /notificationDelivery`` — the email delivery records (``failed`` is
  the worklist; ``pending``/``sent`` are diagnosable) with the full attempt
  history;
- ``POST /notificationDelivery/{id}/resend`` — Idempotency-Key; state-guarded
  409 ``AlreadySent``/``NotResendable`` for non-``failed`` records; an
  audited ``kind: resend`` attempt row with operator + time; a transport
  failure on resend → **200 with the record still ``failed``** + the new
  error recorded (the command succeeded; the send didn't); success →
  ``sent`` + a ``NotificationStateChangeEvent``;
- ``GET /notificationUnresolvedResolution`` — read-only diagnosis;
- ``POST /deadlineSweep`` — 202; Idempotency-Key; DynamoDB run-lock check →
  429 ``SweepAlreadyRunning``; async-invoke ``notifications-sweep`` with
  ``mode: on-demand``.
"""

from __future__ import annotations

import json
import time
from typing import Any

from aws_lambda_powertools import Metrics
from botocore.exceptions import ClientError
from galaxy_common import TmfRequest, TmfResponse
from galaxy_common.auth import current_caller
from galaxy_common.db import transaction
from galaxy_common.handler import tmf_handler
from galaxy_common.idempotency import IdempotencySpec
from galaxy_common.policy import authorize
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from notifications import config, deps, events, notify, repository
from notifications.notifications import (
    apply_fields,
    iso_timestamp,
    paging_headers,
    parse_fields,
    parse_paging,
)

__all__ = [
    "list_notification_delivery_handler",
    "list_notification_unresolved_resolution_handler",
    "resend_notification_delivery_handler",
    "trigger_deadline_sweep_handler",
]

_metrics = Metrics()

#: The Cedar action/resource for the operations surface (design › Security
#: and IAM — the additive Identity policies (task 8.2) bind these names).
OPS_ACTION = "operateNotifications"
OPS_RESOURCE = "NotificationOperations"

#: The fixed run-lock item (the sweep overlap guard; TTL 30 min).
RUN_LOCK_ID = "sweep-run-lock"
RUN_LOCK_TTL_S = 30 * 60

_DELIVERY_STATES = frozenset({"pending", "sent", "failed"})

_DELIVERY_FIELDS = frozenset(
    {
        "notificationId",
        "recipientUserId",
        "recipientEmail",
        "subject",
        "state",
        "lastError",
        "attempts",
        "orderId",
        "sourceEventId",
        "correlationId",
        "createdDate",
        "lastUpdated",
    }
)

_UNRESOLVED_FIELDS = frozenset(
    {
        "ruleId",
        "ruleName",
        "category",
        "sourceRef",
        "specifierKind",
        "specifierValue",
        "detail",
        "createdDate",
    }
)


def _authorize_ops() -> None:
    """The Cedar decision (fail closed — 503 on policy outage). The
    identity-directory interactions run through the directory provider (board
    m-2674; ADR-0034) — the dedicated cluster does not host the identity
    directory tables."""
    authorize(
        action=OPS_ACTION,
        resource=OPS_RESOURCE,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
        directory_provider=deps.get_directory_provider(),
    )


# --------------------------------------------------------------------------
# The delivery list
# --------------------------------------------------------------------------


def _delivery_response(
    row: dict[str, Any], attempts: list[dict[str, Any]]
) -> dict[str, Any]:
    delivery_id = str(row["id"])
    return {
        "id": delivery_id,
        "href": f"{config.BASE_PATH}/notificationDelivery/{delivery_id}",
        "@type": "NotificationDelivery",
        "notificationId": row["id"],
        "recipientUserId": row["recipient_user_id"],
        "recipientEmail": row.get("recipient_email"),
        "subject": row["title"],
        "state": row.get("delivery_state"),
        "lastError": row.get("delivery_last_error"),
        "attempts": [
            {
                "attemptNo": attempt["attempt_no"],
                "kind": attempt["kind"],
                "status": attempt["status"],
                "errorReason": attempt.get("error_reason"),
                "operatorUserId": attempt.get("operator_user_id"),
                "createdAt": iso_timestamp(attempt.get("created_at")),
            }
            for attempt in attempts
        ],
        "orderId": row.get("order_id"),
        "sourceEventId": row["source_event_id"],
        "correlationId": row["correlation_id"],
        "createdDate": iso_timestamp(row.get("created_at")),
        "lastUpdated": iso_timestamp(row.get("updated_at")),
    }


def list_deliveries(request: TmfRequest) -> TmfResponse:
    """``GET /notificationDelivery`` — the operations view of the email
    channel."""
    _authorize_ops()
    offset, limit = parse_paging(request)
    fields = parse_fields(request, _DELIVERY_FIELDS)
    state = request.query.get("state")
    if state is not None and state not in _DELIVERY_STATES:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidValue",
            message=f"unknown state '{state}'",
        )
    recipient = request.query.get("recipientUserId")
    if recipient is not None and not recipient:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidValue",
            message="recipientUserId must be non-empty",
        )
    order_id = request.query.get("orderId")
    if order_id is not None and not order_id:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidValue",
            message="orderId must be non-empty",
        )

    def work(conn: Any) -> tuple[list[dict[str, Any]], int]:
        rows, total = repository.list_deliveries(
            conn,
            state=state,
            recipient_user_id=recipient,
            order_id=order_id,
            offset=offset,
            limit=limit,
        )
        # RC-N4: ONE batched attempt fetch for the whole page (no per-row
        # point queries), grouped per delivery.
        attempts_by_delivery = repository.list_attempts_for_deliveries(
            conn, [str(row["id"]) for row in rows]
        )
        items = [
            _delivery_response(row, attempts_by_delivery.get(str(row["id"]), []))
            for row in rows
        ]
        return items, total

    items, total = transaction(work, provider=deps.get_provider())
    items = apply_fields(
        items,
        fields,
        frozenset(
            {
                "notificationId",
                "recipientUserId",
                "subject",
                "state",
                "attempts",
                "createdDate",
                "lastUpdated",
            }
        ),
    )
    return TmfResponse(
        status=200, body=items, headers=paging_headers(total, len(items))
    )


# --------------------------------------------------------------------------
# The audited resend
# --------------------------------------------------------------------------


def resend_delivery(request: TmfRequest, delivery_id: str) -> TmfResponse:
    """``POST /notificationDelivery/{id}/resend`` — the designed recovery
    after the bounded automatic retries are exhausted (audited: the attempt
    row records the acting operator's user id and the time)."""
    _authorize_ops()
    caller = current_caller()
    operator = caller.subject if caller is not None else "unknown"

    def load(conn: Any) -> dict[str, Any] | None:
        return repository.get_delivery(conn, delivery_id)

    record = transaction(load, provider=deps.get_provider())
    if record is None:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND, message="Notification delivery not found"
        )
    state = record.get("delivery_state")
    if state == "sent":
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="AlreadySent",
            message="delivery is already sent",
        )
    if state != "failed":
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="NotResendable",
            message="only a failed delivery can be resent",
        )

    # The resend is synchronous: bounded in-invocation attempts (the same
    # policy as automatic sends), each recorded as an audited resend row.
    active_transport = deps.get_transport()
    recipient_email = record.get("recipient_email")
    if recipient_email is None:
        # Defensive invariant: an email-channel row exists only with a
        # recipient email (the commit path never creates one otherwise).
        # A violation is a server-side defect — raised so the handler
        # contains it as a TMF-shaped 500 (a bare ``assert`` would be
        # stripped under ``-O`` and crash the send loop on ``None``).
        raise RuntimeError("delivery record carries no recipient email")
    last_error: str | None = None
    status = "failed"

    def resend_attempts() -> int:
        def count(conn: Any) -> int:
            return sum(
                1
                for attempt in repository.list_attempts(conn, delivery_id)
                if attempt["kind"] == "resend"
            )

        return transaction(count, provider=deps.get_provider())

    base_no = resend_attempts()
    for offset_no in range(notify.EMAIL_SEND_ATTEMPTS):
        attempt_no = base_no + offset_no + 1
        try:
            active_transport.send(
                to=str(recipient_email),
                from_address="",
                subject=str(record["title"]),
                body=str(record["body"]),
                correlation_id=str(record["correlation_id"]),
            )
            status = "sent"
            last_error = None
        except Exception as exc:  # noqa: BLE001 — an outcome, never fatal
            status = "failed"
            last_error = notify._safe_error_reason(exc)

        def work_attempt(
            conn: Any,
            attempt_no: int = attempt_no,
            status: str = status,
            last_error: str | None = last_error,
        ) -> None:
            repository.insert_delivery_attempt(
                conn,
                delivery_id,
                attempt_no,
                "resend",
                status,
                error_reason=last_error,
                operator_user_id=operator,
            )

        transaction(work_attempt, provider=deps.get_provider())
        _metrics.add_metric("EmailDeliveryAttempts", "Count", 1)
        if status == "sent":
            break
        if offset_no < notify.EMAIL_SEND_ATTEMPTS - 1:
            time.sleep(notify._EMAIL_BACKOFF_S[offset_no])

    def work_outcome(conn: Any) -> None:
        transitioned = repository.update_delivery_outcome(
            conn, delivery_id, status, last_error=last_error
        )
        if transitioned:
            events.write_state_change(
                conn,
                delivery_id,
                {"deliveryState": status, "lastError": last_error},
                correlation_id=str(record["correlation_id"]),
            )

    transaction(work_outcome, provider=deps.get_provider())

    def reload(conn: Any) -> dict[str, Any] | None:
        row = repository.get_delivery(conn, delivery_id)
        if row is None:  # pragma: no cover — the row exists
            return None
        return _delivery_response(row, repository.list_attempts(conn, delivery_id))

    updated = transaction(reload, provider=deps.get_provider())
    assert updated is not None
    return TmfResponse(status=200, body=updated)


# --------------------------------------------------------------------------
# The unresolved-resolution list
# --------------------------------------------------------------------------


def _unresolved_response(row: dict[str, Any]) -> dict[str, Any]:
    record_id = str(row["id"])
    return {
        "id": record_id,
        "href": f"{config.BASE_PATH}/notificationUnresolvedResolution/{record_id}",
        "@type": "NotificationUnresolvedResolution",
        "ruleId": row["rule_id"],
        "ruleName": row.get("rule_name"),
        "category": row["category"],
        "sourceRef": row["source_ref"],
        "specifierKind": row["specifier_kind"],
        "specifierValue": row.get("specifier_value"),
        "detail": row.get("detail"),
        "createdDate": iso_timestamp(row.get("created_at")),
    }


def list_unresolved(request: TmfRequest) -> TmfResponse:
    """``GET /notificationUnresolvedResolution`` — read-only diagnosis."""
    _authorize_ops()
    offset, limit = parse_paging(request)
    fields = parse_fields(request, _UNRESOLVED_FIELDS)
    rule_id = request.query.get("ruleId")
    if rule_id is not None and not rule_id:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidValue",
            message="ruleId must be non-empty",
        )
    category = request.query.get("category")
    if category is not None and category not in {
        "jeopardy",
        "milestone-reached",
        "po-sent",
        "task-due",
        "overdue",
        "at-risk",
    }:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidValue",
            message=f"unknown category '{category}'",
        )

    def work(conn: Any) -> tuple[list[dict[str, Any]], int]:
        return repository.list_unresolved(
            conn, rule_id=rule_id, category=category, offset=offset, limit=limit
        )

    rows, total = transaction(work, provider=deps.get_provider())
    items = [_unresolved_response(row) for row in rows]
    items = apply_fields(
        items,
        fields,
        frozenset({"ruleId", "category", "sourceRef", "specifierKind", "createdDate"}),
    )
    return TmfResponse(
        status=200, body=items, headers=paging_headers(total, len(items))
    )


# --------------------------------------------------------------------------
# The on-demand sweep trigger
# --------------------------------------------------------------------------


def _run_lock_held() -> bool:
    """The overlap guard: the fixed run-lock item present → a run is in
    flight (the sweep's own conditional write is the authority; the trigger
    only reads it to answer 429)."""
    try:
        response = (
            deps.get_run_lock_client()
            .Table(config.run_lock_table())
            .get_item(Key={"lock_id": RUN_LOCK_ID})
        )
    except ClientError:
        # A lock-table outage fails closed toward "running" (a duplicate run
        # is harmless — the checkpoints dedup — but the trigger must not
        # double email sends during an outage).
        return True
    return bool(response.get("Item"))


def trigger_sweep(request: TmfRequest) -> TmfResponse:
    """``POST /deadlineSweep`` — 202 on acceptance; 429 while a run is in
    flight."""
    _authorize_ops()
    if _run_lock_held():
        # TMF-shaped 429 with non-empty code/reason (the contract's 429
        # response; TmfErrorKind has no 429 member — the response is built
        # directly).
        return TmfResponse(
            status=429,
            body={
                "code": "429",
                "reason": "SweepAlreadyRunning",
                "message": "A sweep run is already in flight",
                "status": "429",
            },
        )
    function_name = config.sweep_function_name()
    if not function_name:
        raise TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
            reason="DependencyUnavailable",
            message="the sweep function is not configured",
        )
    payload = {"mode": "on-demand"}
    deps.get_sweep_invoker().invoke(
        FunctionName=function_name,
        InvocationType="Event",
        Payload=json.dumps(payload).encode("utf-8"),
    )
    _metrics.add_metric("SweepTriggers", "Count", 1)
    return TmfResponse(
        status=202, body={"@type": "DeadlineSweepTriggerResult", "status": "accepted"}
    )


# --------------------------------------------------------------------------
# The tmf_handler-wrapped routes
# --------------------------------------------------------------------------


def _list_deliveries_request(request: TmfRequest) -> TmfResponse:
    return list_deliveries(request)


def _resend_request(request: TmfRequest) -> TmfResponse:
    return resend_delivery(request, request.path.rsplit("/", 2)[-2])


def _list_unresolved_request(request: TmfRequest) -> TmfResponse:
    return list_unresolved(request)


def _trigger_sweep_request(request: TmfRequest) -> TmfResponse:
    return trigger_sweep(request)


list_notification_delivery_handler = tmf_handler(
    _list_deliveries_request,
    auth=config.auth_config(),
    handler_name="notificationDelivery.list",
)

resend_notification_delivery_handler = tmf_handler(
    _resend_request,
    auth=config.auth_config(),
    idempotency=IdempotencySpec(required=True),
    handler_name="notificationDelivery.resend",
)

list_notification_unresolved_resolution_handler = tmf_handler(
    _list_unresolved_request,
    auth=config.auth_config(),
    handler_name="notificationUnresolvedResolution.list",
)

trigger_deadline_sweep_handler = tmf_handler(
    _trigger_sweep_request,
    auth=config.auth_config(),
    idempotency=IdempotencySpec(required=True),
    handler_name="deadlineSweep.trigger",
)
