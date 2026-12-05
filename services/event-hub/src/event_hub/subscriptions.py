"""``hub`` handler — TMF688 hub/listener registration (design › Q1/Q4).

Operations (contract › /hub): ``registerListener`` (POST), ``listHub``
(GET), ``retrieveHub`` (GET /hub/{id}), ``unregisterListener`` (DELETE).
Registration is idempotent via ``Idempotency-Key`` (required on POST);
unregistration carries a natural key (the subscription id) and needs no
gateway key. Every operation is decided by the policy service (fail closed:
403 deny / 503 unavailable) before any work.

Registration flow (design › Register):

1. validate callback (``sqs:<consumerId>``) and query grammar → ``400``;
2. DSQL transaction: one-active-per-consumer check → insert
   ``event_subscription`` (``state='active'``); a second active registration
   for the same consumer → ``409 AlreadyRegistered`` (the check-then-insert
   race is OCC-safe: the loser retries and sees the winner's row);
3. provision the delivery pipeline (queue + DLQ + rule — ``provisioning``);
   on failure **compensate**: the row goes ``retired`` (audit trail) and the
   exception re-raises — the idempotency gateway does not consume the key, so
   the client retries with the same key and provisioning converges;
4. ``201`` + the ``Hub`` resource + ``Location`` header.

Unregistration flow (design › Unregister): read the row (404 when unknown or
already retired) → ``DisableRule`` (delivery stops immediately) → retire the
row → best-effort hub-owned queue deletion (``OrphanQueue`` metric on
failure, never blocks the 204). Pre-provisioned queues are left to their
owning stack.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any

from aws_lambda_powertools import Metrics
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
from galaxy_common.policy import authorize
from pydantic import BaseModel, Field, ValidationError

from event_hub import config, deps, provisioning
from event_hub.tmf_helpers import (
    apply_fields,
    apply_fields_one,
    iso_or_none,
    page_headers,
    parse_paging,
    path_id,
    resource,
    uuid_or_404,
    validate_enum_param,
)

__all__ = ["HubCreate", "handler", "hub_business"]

_logger = logging.getLogger(__name__)
_metrics = Metrics()

_ACTIONS = {
    "register": "registerHub",
    "list": "listHub",
    "retrieve": "retrieveHub",
    "unregister": "unregisterHub",
}
_HUB_RESOURCE = "Hub"

_SELECT_COLUMNS = (
    "id, callback, consumer_id, query, query_json, state, queue_name, "
    "dlq_name, rule_name, queue_hub_owned, created_by, created_at, retired_at"
)
_SELECT_ACTIVE_BY_CONSUMER = (
    "SELECT id FROM event_subscription WHERE consumer_id = %s AND state = %s"
)
_INSERT_SUBSCRIPTION = (
    "INSERT INTO event_subscription "
    "(id, callback, consumer_id, query, query_json, state, created_by) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s)"
)
_SELECT_BY_ID = f"SELECT {_SELECT_COLUMNS} FROM event_subscription WHERE id = %s"
_COUNT_SUBSCRIPTIONS = "SELECT COUNT(*) FROM event_subscription"
_COUNT_SUBSCRIPTIONS_BY_STATE = _COUNT_SUBSCRIPTIONS + " WHERE state = %s"
_SELECT_SUBSCRIPTIONS_PAGE = (
    f"SELECT {_SELECT_COLUMNS} FROM event_subscription "
    "ORDER BY created_at LIMIT %s OFFSET %s"
)
_SELECT_SUBSCRIPTIONS_PAGE_BY_STATE = (
    f"SELECT {_SELECT_COLUMNS} FROM event_subscription "
    "WHERE state = %s ORDER BY created_at LIMIT %s OFFSET %s"
)
_RETIRE_SQL = (
    "UPDATE event_subscription SET state = 'retired', retired_at = now() WHERE id = %s"
)
_UPDATE_PROVISIONED_SQL = (
    "UPDATE event_subscription SET queue_name = %s, dlq_name = %s, "
    "rule_name = %s, queue_hub_owned = %s WHERE id = %s"
)


class HubCreate(BaseModel):
    """The ``HubCreate`` request body (contract).

    Only ``callback`` (required) and ``query`` (optional, default "") —
    server fields (``state``, ``consumerId``, queue names) are never
    settable from input (T-16 mass-assignment guard).
    """

    callback: str = Field(min_length=1)
    query: str = ""


def _authorize(operation: str) -> None:
    authorize(
        action=_ACTIONS[operation],
        resource=_HUB_RESOURCE,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )


def _row_to_hub(row: tuple[Any, ...]) -> dict[str, Any]:
    return resource(
        "Hub",
        str(row[0]),
        callback=row[1],
        query=row[3] or "",
        consumerId=row[2],
        state=row[5],
        createdAt=iso_or_none(row[11]),
        retiredAt=iso_or_none(row[12]),
    )


def _load_subscription(conn: Any, subscription_id: Any) -> list[tuple[Any, ...]]:
    return _rows_of(conn.execute(_SELECT_BY_ID, (subscription_id,)))


def register_listener(request: TmfRequest) -> TmfResponse:
    _authorize("register")
    try:
        body = HubCreate.model_validate(request.json)
    except ValidationError as exc:
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput") from exc

    consumer_id = provisioning.validate_callback(body.callback)
    parsed_query = provisioning.validate_query(body.query)

    new_id = uuid.uuid4()
    caller = _caller_subject()

    # Step 2 — one-active-per-consumer check + insert, in one OCC-safe
    # transaction (design › Data model).
    def work(conn: Any) -> None:
        existing = _rows_of(
            conn.execute(_SELECT_ACTIVE_BY_CONSUMER, (consumer_id, "active"))
        )
        if existing:
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="AlreadyRegistered",
                message=f"Consumer {consumer_id} already has an active registration",
            )
        conn.execute(
            _INSERT_SUBSCRIPTION,
            (
                new_id,
                body.callback,
                consumer_id,
                body.query,
                json.dumps(parsed_query),
                "active",
                caller,
            ),
        )

    db.transaction(work, provider=deps.get_provider())

    # Step 3 — provision; compensate on failure (row → retired) and re-raise
    # so the idempotency key is not consumed (the client retries with the
    # same key; CreateQueue/CreateRule are idempotent → convergence).
    try:
        record = provisioning.provision_subscription(
            subscription_id=str(new_id),
            consumer_id=consumer_id,
            parsed_query=parsed_query,
        )
    except Exception:
        _compensate(new_id)
        raise

    def persist(conn: Any) -> None:
        conn.execute(
            _UPDATE_PROVISIONED_SQL,
            (
                record["queue_name"],
                record["dlq_name"],
                record["rule_name"],
                record["queue_hub_owned"],
                new_id,
            ),
        )

    db.transaction(persist, provider=deps.get_provider())

    rows = db.transaction(
        lambda conn: _load_subscription(conn, new_id),
        provider=deps.get_provider(),
    )
    hub_body = apply_fields_one(_row_to_hub(rows[0]), request)
    return TmfResponse(201, hub_body, headers={"Location": hub_body["href"]})


def _compensate(subscription_id: uuid.UUID) -> None:
    """Provisioning failed: retire the row (audit trail) and re-raise."""

    def work(conn: Any) -> None:
        conn.execute(_RETIRE_SQL, (subscription_id,))

    try:
        db.transaction(work, provider=deps.get_provider())
    except Exception:
        # The compensation write itself failed — log with the correlation id
        # and let the original provisioning error propagate (the row stays
        # active; an operator or the next retry reconciles it).
        _logger.exception("registration compensation failed")


def _caller_subject() -> str:
    caller = current_caller()
    return caller.subject if caller is not None else "unknown"


def list_hub(request: TmfRequest) -> TmfResponse:
    _authorize("list")
    offset, limit = parse_paging(request)
    validate_enum_param(request.query, "state", ("active", "retired"))
    state = request.query.get("state")

    def work(conn: Any) -> tuple[int, list[tuple[Any, ...]]]:
        if state is None:
            total_rows = _rows_of(conn.execute(_COUNT_SUBSCRIPTIONS))
            total = int(total_rows[0][0]) if total_rows else 0
            rows = _rows_of(conn.execute(_SELECT_SUBSCRIPTIONS_PAGE, (limit, offset)))
        else:
            total_rows = _rows_of(conn.execute(_COUNT_SUBSCRIPTIONS_BY_STATE, (state,)))
            total = int(total_rows[0][0]) if total_rows else 0
            rows = _rows_of(
                conn.execute(
                    _SELECT_SUBSCRIPTIONS_PAGE_BY_STATE, (state, limit, offset)
                )
            )
        return total, rows

    total, rows = db.transaction(work, provider=deps.get_provider())
    items = apply_fields([_row_to_hub(row) for row in rows], request)
    return TmfResponse(200, items, headers=page_headers(total, len(rows)))


def retrieve_hub(request: TmfRequest) -> TmfResponse:
    _authorize("retrieve")
    subscription_id = uuid_or_404(path_id(request, "hub"))
    rows = db.transaction(
        lambda conn: _load_subscription(conn, subscription_id),
        provider=deps.get_provider(),
    )
    if not rows:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    return TmfResponse(200, apply_fields_one(_row_to_hub(rows[0]), request))


def unregister_listener(request: TmfRequest) -> TmfResponse:
    _authorize("unregister")
    subscription_id = uuid_or_404(path_id(request, "hub"))

    rows = db.transaction(
        lambda conn: _load_subscription(conn, subscription_id),
        provider=deps.get_provider(),
    )
    if not rows:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    row = rows[0]
    if row[5] == "retired":
        # Already unregistered — the natural key is consumed; 404 (contract:
        # re-deleting an already-retired registration returns 404).
        raise TmfApiError(TmfErrorKind.NOT_FOUND)

    # Ordering (design › Unregister): DisableRule BEFORE the row is retired,
    # so every failure mode converges on retry.
    rule_name = row[8]
    if rule_name:
        provisioning.disable_delivery_rule(rule_name=str(rule_name))

    def retire(conn: Any) -> None:
        conn.execute(_RETIRE_SQL, (subscription_id,))

    db.transaction(retire, provider=deps.get_provider())

    # Best-effort queue retirement — only queues the hub created (the
    # ownership tag decided at registration, persisted on the row). A
    # failure is logged + metriced and never blocks the 204 (T-17).
    if bool(row[9]):
        queue_name = row[6]
        dlq_name = row[7]
        if queue_name and dlq_name:
            try:
                provisioning.delete_hub_queues(
                    queue_name=str(queue_name), dlq_name=str(dlq_name)
                )
            except Exception:
                _metrics.add_metric("OrphanQueue", "Count", 1)
                _logger.exception("hub-owned queue deletion failed; queue orphaned")

    return TmfResponse(204)


def hub_business(request: TmfRequest) -> TmfResponse:
    """Dispatch one ``/hub`` request to its operation."""
    method = request.method.upper()
    if method == "GET":
        if path_id(request, "hub"):
            return retrieve_hub(request)
        return list_hub(request)
    if method == "POST":
        if not request.headers.get("idempotency-key"):
            # §8.2 / contract: the registration command requires its key.
            raise TmfApiError(TmfErrorKind.VALIDATION, reason="MissingIdempotencyKey")
        return register_listener(request)
    if method == "DELETE":
        return unregister_listener(request)
    raise TmfApiError(TmfErrorKind.NOT_FOUND)


handler = tmf_handler(
    hub_business,
    idempotency=IdempotencySpec(required=False),
    handler_name="hub",
    auth=config.auth_config(),
)
