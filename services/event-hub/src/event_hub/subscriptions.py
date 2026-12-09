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
3. provision the delivery pipeline (queue + DLQ + rule targeting ONLY the
   probe queue — ``provisioning``);
4. verify delivery is active inside one bounded window (design › D1):
   ``verify_activation`` (rule ``ENABLED`` + the canary observed end to end
   on the probe queue) → ``verify_delivery_policy`` (hub-owned queues) →
   ``swap_targets`` (consumer target attached, probe detached);
5. persist the provisioning record;
6. ``201`` + the ``Hub`` resource + ``Location`` header — delivery is
   **verified active** at the moment of acknowledgment.

Any exception in the verification block routes through the **existing**
``_compensate`` path (the rule is DELETED, the hub-owned queues deleted
best-effort, the row retired) and re-raises — the raised ``TmfApiError``
propagates through the idempotency gateway as an exception (ICA-03), so the
key is **not consumed** and the client retry converges.

Unregistration flow (design › Unregister, ADR-0014): read the row (404 when
unknown or already retired) → ``DeleteRule`` (delivery stops immediately; the
rule is REMOVED, not left disabled) → retire the row. The hub-owned queues
are **NOT** deleted here (DEF-6.2-1): SQS's 60 s queue-name cooldown would
block an immediate re-registration, so the queues are left for re-registration
to reuse and the sweeper reclaims them after a grace period
(``sweeper._reclaim_retired_queues``). Pre-provisioned queues are left to
their owning stack.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any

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
#: The check-then-insert fast-path lookup lives with the reconciliation
#: lookup (CR-5: ``provisioning.SELECT_ACTIVE_BY_CONSUMER`` — one definition).
#: The INSERT carries the one-active-per-consumer guard (rc-3 / board m-0040):
#: ``active_consumer_guard`` = consumer_id while active, NULL once retired;
#: the UNIQUE index (migration 0008) is the race-safe enforcement — the
#: fast-path SELECT is only the fast path (DSQL OCC serializes
#: same-record writes only, so two concurrent same-consumer inserts do NOT
#: conflict; the unique index does).
_INSERT_SUBSCRIPTION = (
    "INSERT INTO event_subscription "
    "(id, callback, consumer_id, query, query_json, state, "
    "active_consumer_guard, created_by) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
)
_SELECT_BY_ID = "SELECT " + _SELECT_COLUMNS + " FROM event_subscription WHERE id = %s"
_COUNT_SUBSCRIPTIONS = "SELECT COUNT(*) FROM event_subscription"
_COUNT_SUBSCRIPTIONS_BY_STATE = _COUNT_SUBSCRIPTIONS + " WHERE state = %s"
_SELECT_SUBSCRIPTIONS_PAGE = (
    "SELECT "
    + _SELECT_COLUMNS
    + " FROM event_subscription ORDER BY created_at LIMIT %s OFFSET %s"
)
_SELECT_SUBSCRIPTIONS_PAGE_BY_STATE = (
    "SELECT "
    + _SELECT_COLUMNS
    + " FROM event_subscription WHERE state = %s ORDER BY created_at LIMIT %s OFFSET %s"
)
#: Retiring frees the guard (NULL) so the consumer can register again.
_RETIRE_SQL = (
    "UPDATE event_subscription SET state = 'retired', retired_at = now(), "
    "active_consumer_guard = NULL WHERE id = %s"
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

    # Step 2 — one-active-per-consumer: the SELECT is the fast path; the
    # UNIQUE index on active_consumer_guard (migration 0008) is the race-safe
    # enforcement (rc-3 / board m-0040): two concurrent same-consumer inserts
    # do NOT OCC-conflict (different UUID PKs), so the loser violates the
    # unique index → UniqueViolation → 409 AlreadyRegistered.
    def work(conn: Any) -> None:
        existing = _rows_of(
            conn.execute(
                provisioning.SELECT_ACTIVE_BY_CONSUMER, (consumer_id, "active")
            )
        )
        if existing:
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="AlreadyRegistered",
                message=f"Consumer {consumer_id} already has an active registration",
            )
        try:
            conn.execute(
                _INSERT_SUBSCRIPTION,
                (
                    new_id,
                    body.callback,
                    consumer_id,
                    body.query,
                    json.dumps(parsed_query),
                    "active",
                    consumer_id,  # active_consumer_guard
                    caller,
                ),
            )
        except psycopg.errors.UniqueViolation as exc:
            # Race backstop: a concurrent same-consumer registration won the
            # guard. Roll back and map to the contract's 409.
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="AlreadyRegistered",
                message=f"Consumer {consumer_id} already has an active registration",
            ) from exc

    db.transaction(work, provider=deps.get_provider())

    # Step 3 — provision; compensate on failure (delete the rule, retire the
    # row) and re-raise so the idempotency key is not consumed (the client
    # retries with the same key; CreateQueue/CreateRule are idempotent and
    # the rule name is deterministic per consumer → convergence).
    try:
        record = provisioning.provision_subscription(
            subscription_id=str(new_id),
            consumer_id=consumer_id,
            parsed_query=parsed_query,
        )
    except Exception:
        _compensate(new_id)
        raise

    # Step 4 — activation verification (design › D1): the acknowledgment is
    # meaningful only when delivery is proven active. Any exception in this
    # block routes through the existing compensation path (the rule is
    # DELETED, hub-owned queues deleted best-effort, the row retired) and
    # re-raises — the raised TmfApiError propagates through the idempotency
    # gateway as an exception (ICA-03), so the key is NOT consumed and the
    # client retry converges.
    try:
        # CR-3: the deadline goes through the SAME clock seam as
        # verify_activation (provisioning._monotonic) so a test that advances
        # a fake clock through a non-zero budget cannot desynchronize the two.
        deadline = provisioning._monotonic() + config.activation_budget_s()
        provisioning.verify_activation(
            subscription_id=str(new_id),
            rule_name=str(record["rule_name"]),
            parsed_query=parsed_query,
            deadline=deadline,
        )
        provisioning.verify_delivery_policy(
            queue_name=str(record["queue_name"]),
            queue_hub_owned=bool(record["queue_hub_owned"]),
        )
        provisioning.swap_targets(
            rule_name=str(record["rule_name"]),
            consumer_queue_arn=provisioning.queue_arn(str(record["queue_name"])),
        )
    except Exception:
        _compensate(new_id, record=record)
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

    # rc-2: a persist failure must NOT strand an active row whose rule can
    # never be stopped — compensate with the in-memory provisioning record
    # (delete the rule, delete the hub-owned queues best-effort, retire the
    # row) and re-raise (the idempotency key is not consumed).
    try:
        db.transaction(persist, provider=deps.get_provider())
    except Exception:
        _compensate(new_id, record=record)
        raise

    rows = db.transaction(
        lambda conn: _load_subscription(conn, new_id),
        provider=deps.get_provider(),
    )
    hub_body = apply_fields_one(_row_to_hub(rows[0]), request)
    return TmfResponse(201, hub_body, headers={"Location": hub_body["href"]})


def _compensate(
    subscription_id: uuid.UUID, record: dict[str, Any] | None = None
) -> None:
    """Registration failed: remove delivery, retire the row (audit trail).

    ``record`` (the in-memory provisioning result) is present when the
    failure happened AFTER provisioning (the activation-verification window
    or the persist window, rc-2): the rule is DELETED (ADR-0014 — never
    left disabled) and the hub-owned queues deleted best-effort so a
    stranded row never keeps delivering and nothing leaks. Without a record
    (the provisioning itself failed) only the row is retired — the
    provisioned resources, if any, are idempotently re-converged by the
    client retry (deterministic rule/queue names).
    """
    if record is not None:
        try:
            provisioning.delete_delivery_rule(rule_name=str(record["rule_name"]))
        except Exception:
            _logger.exception("compensation: rule deletion failed")
        if record["queue_hub_owned"]:
            try:
                provisioning.delete_hub_queues(
                    queue_name=str(record["queue_name"]),
                    dlq_name=str(record["dlq_name"]),
                )
            except Exception:
                _logger.exception("compensation: queue deletion failed")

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

    # Ordering (design › Unregister): DeleteRule BEFORE the row is retired,
    # so every failure mode converges on retry. The rule is REMOVED (not
    # left disabled — ADR-0014), so no orphaned rules accumulate and
    # re-registration with a different query converges. A stranded row (the
    # persist window failed, rc-2) carries rule_name NULL — the deterministic
    # per-consumer rule name is re-derived from consumer_id so the existing
    # rule is still removed (delivery stops; the spec-critical step).
    rule_name = row[8] or provisioning.rule_name_for(str(row[2]))
    if rule_name:
        provisioning.delete_delivery_rule(rule_name=str(rule_name))

    def retire(conn: Any) -> None:
        conn.execute(_RETIRE_SQL, (subscription_id,))

    db.transaction(retire, provider=deps.get_provider())

    # Queue retirement is DEFERRED (DEF-6.2-1): the hub-owned queues are
    # NOT deleted here. SQS enforces a 60 s cooldown on a deleted queue's
    # NAME, so a synchronous delete would make an immediate re-registration
    # of the same consumer fail (the deterministic queue name cannot be
    # re-created yet). The queues stay in place for re-registration to
    # reuse (``_ensure_queue`` is ensure-idempotent) and the sweeper
    # reclaims them after a grace period > 60 s
    # (``sweeper._reclaim_retired_queues``). Pre-provisioned queues were
    # never touched (T-17 — the owning stack owns them).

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
