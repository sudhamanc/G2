"""``deadLetter`` handler — list / inspect / redrive (design › Redrive).

The dead-letter resource id is the **SQS ``MessageId``** — for standard queues
the original ``MessageId`` is preserved when SQS moves a message to the DLQ
(only FIFO replaces the dedup id), and a redrive (``SendMessage`` back)
creates a **new** ``MessageId``. The envelope ``eventId`` travels inside the
message body (``detail.data.eventId``) and is recorded in the audit, but is
**not** the lookup key.

The view is **live, not an index**: DLQ contents are not replicated into DSQL
(showcase volumes; a stored index would add a consumer-side write path for no
benefit here). List/inspect receive **without deleting** across the active
registrations' DLQs (long poll 1 s, up to 3 pages × 10 messages); paging is
applied in-hub after collection.

Redrive (``POST /deadLetter/{id}/redrive``, idempotent via the gateway):

1. match the ``MessageId`` across the active DLQs (first match wins —
   ``MessageId``s are unique per message); not found anywhere → ``404
   NotFound`` with non-empty ``code``/``reason``, **nothing touched**;
2. ``SendMessage`` the original body + message attributes back to the
   **source** queue (the consumer's receive counter restarts; the ESM
   redelivers);
3. ``DeleteMessage`` from the DLQ with the receipt handle;
4. insert ``event_redrive_audit`` (``outcome='redriven'``, operator subject,
   ``event_id`` when the body parses). A failure of steps 2–3 after the
   receive → audit ``outcome='failed'`` → ``503``; the message stays in the
   DLQ (the receive visibility expires and it returns);
5. ``200`` + ``RedriveResult {messageId, consumerId, eventId, redrivenAt}``.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from aws_lambda_powertools import Metrics
from botocore.exceptions import ClientError
from galaxy_common import (
    IdempotencySpec,
    TmfApiError,
    TmfErrorKind,
    TmfRequest,
    TmfResponse,
    db,
    tmf_handler,
)
from galaxy_common.auth import current_caller
from galaxy_common.db import _rows_of
from galaxy_common.observability import get_correlation
from galaxy_common.policy import authorize

from event_hub import config, deps
from event_hub.tmf_helpers import (
    page_headers,
    parse_paging,
    path_id,
    resource,
)

__all__ = [
    "FoundMessage",
    "dead_letter_business",
    "handler",
    "list_dead_letters",
    "redrive_dead_letter",
    "retrieve_dead_letter",
]

_logger = logging.getLogger(__name__)
_metrics = Metrics()

#: boto3 error codes meaning "the queue does not exist" (test-eh-5: a missing
#: DLQ skips that registration, never fails the whole listing).
_QUEUE_MISSING_CODES = frozenset(
    {"QueueDoesNotExist", "AWS.SimpleQueueService.NonExistentQueue"}
)

_ACTIONS = {
    "list": "listDeadLetter",
    "retrieve": "retrieveDeadLetter",
    "redrive": "redriveDeadLetter",
}
_DL_RESOURCE = "DeadLetterMessage"

#: The active registrations whose DLQs are searched (ordered by created_at).
_SELECT_ACTIVE_DLQS = (
    "SELECT consumer_id, queue_name, dlq_name FROM event_subscription "
    "WHERE state = %s ORDER BY created_at"
)

#: The append-only redrive audit (design › Data model).
_INSERT_AUDIT = (
    "INSERT INTO event_redrive_audit "
    "(consumer_id, message_id, event_id, operator, outcome, correlation_id) "
    "VALUES (%s, %s, %s, %s, %s, %s)"
)

#: Receive-without-delete paging budget (design › Redrive): 3 pages × 10.
_MAX_PAGES = 3
_PAGE_SIZE = 10

#: rc-1: the VIEW receives (list / inspect) use visibility_timeout=0 — a
#: received message must stay immediately re-visible, so a list followed by
#: an inspect or a redrive seconds later still finds the message (the view is
#: repeatable). Only the REDRIVE search receive (the one that will
#: SendMessage-back + DeleteMessage) uses a short visibility window, which
#: guards against a concurrent double-redrive.
_VIEW_VISIBILITY_S = 0
_REDRIVE_VISIBILITY_S = 30


@dataclass(frozen=True)
class FoundMessage:
    """A message found in an active registration's DLQ (receive-without-delete)."""

    consumer_id: str
    queue_name: str
    dlq_url: str
    message_id: str
    receipt_handle: str
    body: str
    message_attributes: dict[str, Any]
    approximate_receive_count: int | None
    approximate_first_receive_timestamp: str | None


def _authorize(operation: str) -> None:
    authorize(
        action=_ACTIONS[operation],
        resource=_DL_RESOURCE,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _active_registrations() -> list[tuple[str, str, str]]:
    """The active registrations' ``(consumer_id, queue_name, dlq_name)``."""

    def work(conn: Any) -> list[tuple[str, str, str]]:
        rows = _rows_of(conn.execute(_SELECT_ACTIVE_DLQS, ("active",)))
        return [(str(r[0]), str(r[1]), str(r[2])) for r in rows if r[2]]

    return db.transaction(work, provider=deps.get_provider())


def _receive_pages(dlq_url: str, *, visibility_timeout: int) -> list[dict[str, Any]]:
    """Up to 3 pages × 10 messages, receive **without** deleting.

    ``visibility_timeout`` follows rc-1: 0 for the view receives (the message
    stays immediately re-visible), a short window only for the redrive search.

    test-eh-4: with visibility 0 the messages stay immediately re-visible and
    SQS hands back the SAME oldest messages on every page — so the pages are
    deduped by ``MessageId`` and paging STOPS when a page adds nothing new
    (otherwise the live view returns the same messages repeatedly and never
    advances).
    """
    sqs = deps.get_sqs()
    messages: list[dict[str, Any]] = []
    seen: set[str] = set()
    for _ in range(_MAX_PAGES):
        response = sqs.receive_message(
            queue_url=dlq_url,
            max_number_of_messages=_PAGE_SIZE,
            wait_time_seconds=1,
            visibility_timeout=visibility_timeout,
        )
        batch = response.get("Messages") or []
        new = [m for m in batch if str(m.get("MessageId", "")) not in seen]
        for message in new:
            seen.add(str(message.get("MessageId", "")))
        messages.extend(new)
        # Stop on a short page OR when the page added nothing new (the
        # visibility-0 repeat case) — paging further cannot advance.
        if len(batch) < _PAGE_SIZE or not new:
            break
    return messages


def _to_found(
    consumer_id: str, queue_name: str, dlq_url: str, message: dict[str, Any]
) -> FoundMessage:
    attributes = message.get("Attributes") or {}
    receive_count = attributes.get("ApproximateReceiveCount")
    first_receive = attributes.get("ApproximateFirstReceiveTimestamp")
    return FoundMessage(
        consumer_id=consumer_id,
        queue_name=queue_name,
        dlq_url=dlq_url,
        message_id=str(message.get("MessageId", "")),
        receipt_handle=str(message.get("ReceiptHandle", "")),
        body=str(message.get("Body", "")),
        message_attributes=dict(message.get("MessageAttributes") or {}),
        approximate_receive_count=int(receive_count) if receive_count else None,
        approximate_first_receive_timestamp=(
            str(first_receive) if first_receive else None
        ),
    )


def _dlq_url_or_none(sqs: Any, dlq_name: str) -> str | None:
    """The DLQ URL, or None when the queue does not exist (test-eh-5).

    A stranded active row (a failed unregister) can point at a deleted DLQ;
    one missing DLQ must not 500 the WHOLE listing (or search) — log + emit
    the ``OrphanQueue`` metric and skip that registration.
    """
    try:
        response = sqs.get_queue_url(queue_name=dlq_name)
        return str(response["QueueUrl"])
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code in _QUEUE_MISSING_CODES:
            _metrics.add_metric("OrphanQueue", "Count", 1)
            _logger.warning(
                "active registration's DLQ is missing; skipping it",
                extra={"dlq_name": dlq_name},
            )
            return None
        raise


def _search_all() -> list[FoundMessage]:
    """Every message in every active registration's DLQ (the live view)."""
    sqs = deps.get_sqs()
    found: list[FoundMessage] = []
    for consumer_id, _queue_name, dlq_name in _active_registrations():
        dlq_url = _dlq_url_or_none(sqs, dlq_name)
        if dlq_url is None:
            continue  # test-eh-5: a missing DLQ skips, never fails the listing
        for message in _receive_pages(dlq_url, visibility_timeout=_VIEW_VISIBILITY_S):
            found.append(_to_found(consumer_id, _queue_name, dlq_url, message))
    return found


def _search_for_message(
    message_id: str, *, visibility_timeout: int
) -> FoundMessage | None:
    """First match across the active DLQs (MessageIds are unique per message).

    ``visibility_timeout`` follows rc-1: 0 for the inspect (view) receive, a
    short window for the redrive search receive. A missing DLQ is skipped
    (test-eh-5) — the search continues across the remaining registrations.
    """
    sqs = deps.get_sqs()
    for consumer_id, _queue_name, dlq_name in _active_registrations():
        dlq_url = _dlq_url_or_none(sqs, dlq_name)
        if dlq_url is None:
            continue
        for message in _receive_pages(dlq_url, visibility_timeout=visibility_timeout):
            if str(message.get("MessageId", "")) == message_id:
                return _to_found(consumer_id, _queue_name, dlq_url, message)
    return None


def _extract_event_id(body: str) -> str | None:
    """The envelope ``eventId`` (``detail.data.eventId``) when the body parses."""
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    detail = parsed.get("detail")
    if not isinstance(detail, dict):
        return None
    data = detail.get("data")
    if not isinstance(data, dict):
        return None
    event_id = data.get("eventId")
    return str(event_id) if event_id else None


def _body_resource(body: str) -> Any:
    """The message body as the contract's object shape (raw text wrapped)."""
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return {"raw": body}
    if isinstance(parsed, dict):
        return parsed
    return {"raw": body}


def _to_resource(found: FoundMessage) -> dict[str, Any]:
    return resource(
        _DL_RESOURCE,
        found.message_id,
        consumerId=found.consumer_id,
        messageId=found.message_id,
        approximateReceiveCount=found.approximate_receive_count,
        approximateFirstReceiveTimestamp=found.approximate_first_receive_timestamp,
        body=_body_resource(found.body),
    )


def _write_audit(
    *,
    consumer_id: str,
    message_id: str,
    event_id: str | None,
    operator: str,
    outcome: str,
) -> None:
    correlation = get_correlation()
    correlation_id = correlation.correlation_id if correlation else None

    def work(conn: Any) -> None:
        conn.execute(
            _INSERT_AUDIT,
            (consumer_id, message_id, event_id, operator, outcome, correlation_id),
        )

    db.transaction(work, provider=deps.get_provider())


def list_dead_letters(request: TmfRequest) -> TmfResponse:
    _authorize("list")
    offset, limit = parse_paging(request)
    consumer_filter = request.query.get("consumerId")

    found = _search_all()
    if consumer_filter:
        found = [item for item in found if item.consumer_id == consumer_filter]
    total = len(found)
    page = found[offset : offset + limit]
    items = [_to_resource(item) for item in page]
    return TmfResponse(200, items, headers=page_headers(total, len(items)))


def retrieve_dead_letter(request: TmfRequest) -> TmfResponse:
    _authorize("retrieve")
    message_id = path_id(request, "deadLetter")
    if not message_id:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    found = _search_for_message(message_id, visibility_timeout=_VIEW_VISIBILITY_S)
    if found is None:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND, message="Dead-lettered message not found"
        )
    return TmfResponse(200, _to_resource(found))


def redrive_dead_letter(request: TmfRequest) -> TmfResponse:
    _authorize("redrive")
    message_id = path_id(request, "deadLetter")
    if not message_id:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    found = _search_for_message(message_id, visibility_timeout=_REDRIVE_VISIBILITY_S)
    if found is None:
        # Unknown message id → 404 with non-empty code/reason; nothing touched.
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND, message="Dead-lettered message not found"
        )

    caller = current_caller()
    operator = caller.subject if caller is not None else "unknown"
    event_id = _extract_event_id(found.body)

    # Steps 2–3: send back to the SOURCE queue, then delete from the DLQ. A
    # failure after the receive audits ``failed`` → 503; the message stays in
    # the DLQ (the receive visibility expires and it returns).
    sqs = deps.get_sqs()
    source_url_response = sqs.get_queue_url(queue_name=found.queue_name)
    try:
        sqs.send_message(
            queue_url=str(source_url_response["QueueUrl"]),
            message_body=found.body,
            message_attributes=found.message_attributes or None,
        )
        sqs.delete_message(queue_url=found.dlq_url, receipt_handle=found.receipt_handle)
    except Exception:
        _write_audit(
            consumer_id=found.consumer_id,
            message_id=found.message_id,
            event_id=event_id,
            operator=operator,
            outcome="failed",
        )
        _logger.exception("redrive failed; the message stays in the dead-letter")
        raise TmfApiError(TmfErrorKind.DOWNSTREAM_UNAVAILABLE) from None

    _write_audit(
        consumer_id=found.consumer_id,
        message_id=found.message_id,
        event_id=event_id,
        operator=operator,
        outcome="redriven",
    )
    return TmfResponse(
        200,
        {
            "messageId": found.message_id,
            "consumerId": found.consumer_id,
            "eventId": event_id,
            "redrivenAt": datetime.now(UTC).isoformat(),
        },
    )


def dead_letter_business(request: TmfRequest) -> TmfResponse:
    """Dispatch one ``/deadLetter`` request to its operation."""
    method = request.method.upper()
    if method == "GET":
        if path_id(request, "deadLetter"):
            return retrieve_dead_letter(request)
        return list_dead_letters(request)
    if method == "POST":
        if not request.headers.get("idempotency-key"):
            # §8.2 / contract: the redrive command requires its key.
            raise TmfApiError(TmfErrorKind.VALIDATION, reason="MissingIdempotencyKey")
        return redrive_dead_letter(request)
    raise TmfApiError(TmfErrorKind.NOT_FOUND)


handler = tmf_handler(
    dead_letter_business,
    idempotency=IdempotencySpec(required=False),
    handler_name="deadLetter",
    auth=config.auth_config(),
)
