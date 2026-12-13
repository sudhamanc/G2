"""The callback-correlation store (design §2.2, §4.1, §4.3; ADR-0017).

``galaxy-hub-callback-correlation`` — one item per
``(systemId, externalRef)``, pk ``<systemId>#<externalRef>``, TTL
``now + GALAXY_CORRELATION_TTL_DAYS`` (default 7 days). The access layer
for the state machine:

- **registration** (invoke, step 11): conditional ``PutItem
  attribute_not_exists(pk)`` **before** the invoke response returns (the
  target only learns the external ref from that response, so the
  correlation exists before any callback can arrive — race close, §4.3);
- **completion** (receiver / poll): the exactly-once point — a
  conditional ``UpdateItem`` with ``ConditionExpression state = :pending``;
  a ``completed`` row is a duplicate no-op; a missing row is stored
  ``audit-only`` (answered 202);
- **late registration** (§4.3): the registration's ``PutItem`` hits
  ``ConditionalCheckFailedException`` → the existing row is read:
  ``audit-only`` → **adopted** (the stored completion is routed to the
  caller now and the row moves to ``completed`` with caller/mode/
  callbackId via :meth:`CorrelationStore.adopt_audit`); ``completed``/
  ``pending`` → ``duplicate-external-ref`` (non-retryable);
- **delivery** (§4.4): ``mark_delivered`` / ``record_delivery_failure`` /
  ``scan_undelivered`` for the fast path and the delivery sweeper.

``confirmationId`` is a UUIDv4 generated **at completion time**, stored on
the row and stable across redeliveries (the caller dedupes on
``externalRef``; the id is informational for audit correlation).

No secrets or payload content beyond the mapped result (business-
confidential, TTL-bounded, never logged in full). The table surface is
constructor-injected — the delivered raw-value pattern over the boto3
DynamoDB *resource* (the event-hub ``Boto3DdbClient`` precedent); moto
drives the tests.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Protocol

from botocore.exceptions import ClientError
from galaxy_common.jsonsafe import json_safe

__all__ = [
    "CompletionOutcome",
    "CorrelationStore",
    "RegistrationOutcome",
]


def _ddb_safe(value: Any) -> Any:
    """Recursively convert floats to Decimal (boto3's DynamoDB serializer
    rejects float for N attributes); everything else passes through."""
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, dict):
        return {key: _ddb_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_ddb_safe(item) for item in value]
    return value


#: The state values (design §4.1).
STATE_PENDING = "pending"
STATE_COMPLETED = "completed"
STATE_AUDIT_ONLY = "audit-only"

#: Bounded re-read loop for the complete() races (§4.3).
_MAX_ATTEMPTS = 3


class RegistrationOutcome(Enum):
    """The invoke-registration result (design §3.2 step 11 / §4.3)."""

    #: The ``pending`` row was created — the invoke returns normally.
    REGISTERED = "registered"
    #: A late callback already stored an ``audit-only`` completion for this
    #: ref: the caller adopts the stored result (routes it now) and moves
    #: the row to ``completed`` via :meth:`CorrelationStore.adopt_audit`.
    ADOPT_AUDIT = "adopt-audit"
    #: The ref is already ``completed`` or ``pending`` — the invoke fails
    #: as ``duplicate-external-ref`` (non-retryable).
    DUPLICATE = "duplicate"


class CompletionOutcome(Enum):
    """The receiver/poll completion result (design §4.1/§4.2 step 5)."""

    #: This call recorded the completion (the conditional write won).
    COMPLETED = "completed"
    #: The ref was already completed (or audit-stored) — a no-op.
    DUPLICATE = "duplicate"
    #: No correlation row existed: the completion was stored ``audit-only``
    #: (answered 202; a late registration adopts it — §4.3).
    STORED_FOR_AUDIT = "stored-for-audit"


class CorrelationTable(Protocol):
    """The bound-table surface (boto3 resource Table or a test fake).

    Raw-value semantics: items, keys and expression values are plain
    Python values (the resource serializes/deserializes internally).
    """

    def get_item(self, *, Key: dict[str, Any]) -> dict[str, Any]: ...

    def put_item(
        self, *, Item: dict[str, Any], ConditionExpression: str | None = None
    ) -> dict[str, Any]: ...

    def update_item(self, **kwargs: Any) -> dict[str, Any]: ...

    def scan(self, **kwargs: Any) -> dict[str, Any]: ...


def _is_conditional_failure(exc: BaseException) -> bool:
    """True for DynamoDB's ConditionalCheckFailedException (never message
    matching — the attribute-based detection rule)."""
    if isinstance(exc, ClientError):
        error = exc.response.get("Error", {})
        return bool(error.get("Code") == "ConditionalCheckFailedException")
    return type(exc).__name__ == "ConditionalCheckFailedException"


def _iso(epoch_seconds: float) -> str:
    return datetime.fromtimestamp(epoch_seconds, tz=UTC).isoformat()


class CorrelationStore:
    """The correlation-store access layer (see the module docstring)."""

    def __init__(
        self,
        *,
        table: CorrelationTable,
        ttl_days: int = 7,
        clock: Callable[[], float] = time.time,
        uuid_factory: Callable[[], str] = lambda: str(uuid.uuid4()),
    ) -> None:
        self._table = table
        self._ttl_days = ttl_days
        self._clock = clock
        self._uuid = uuid_factory

    @staticmethod
    def pk(system_id: str, external_ref: str) -> str:
        """The partition key: ``<systemId>#<externalRef>`` (design §2.2)."""
        return f"{system_id}#{external_ref}"

    # -- reads ----------------------------------------------------------------
    def get(self, *, system_id: str, external_ref: str) -> dict[str, Any] | None:
        """The row, or None (the poll path reads ``completed``/``audit-only``
        rows straight from here — no target call).

        Numbers are coerced Decimal → int/float at the read boundary
        (BB-DEV-5): boto3's default deserializer returns DynamoDB numbers as
        ``Decimal``, which ``json.dumps`` rejects — every echo path (poll
        step 2a, the delivery sweeper, the late-registration adoption) is
        JSON-safe at the source.
        """
        response = self._table.get_item(Key={"pk": self.pk(system_id, external_ref)})
        item = response.get("Item")
        if not isinstance(item, dict):
            return None
        safe: dict[str, Any] = json_safe(item)
        return safe

    # -- registration (invoke, step 11) -----------------------------------------
    def register_pending(
        self,
        *,
        system_id: str,
        external_ref: str,
        caller: str,
        mode: str,
        operation: str,
        callback_id: str | None = None,
    ) -> tuple[RegistrationOutcome, dict[str, Any] | None]:
        """Conditional ``PutItem attribute_not_exists(pk)`` — the race close.

        Returns ``(REGISTERED, None)`` when the ``pending`` row was created;
        on ``ConditionalCheckFailedException`` the existing row decides
        (§4.3): ``audit-only`` → ``(ADOPT_AUDIT, row)``; ``completed`` or
        ``pending`` → ``(DUPLICATE, row)`` (the service classifies
        ``duplicate-external-ref``, non-retryable). The row's ``mode``
        always comes from ``hub_caller`` at invoke time (F-06) — the caller
        passes it in; a request-supplied ``callbackId`` is stored **only**
        for durable-mode rows (the service enforces F-06 before calling).
        """
        now = self._clock()
        item: dict[str, Any] = {
            "pk": self.pk(system_id, external_ref),
            "state": STATE_PENDING,
            "caller": caller,
            "mode": mode,
            "operation": operation,
            "delivered": False,
            "deliveryAttempts": 0,
            "createdAt": _iso(now),
            "ttl": int(now + self._ttl_days * 86400),
        }
        if callback_id is not None:
            item["callbackId"] = callback_id
        try:
            self._table.put_item(
                Item=item, ConditionExpression="attribute_not_exists(pk)"
            )
            return RegistrationOutcome.REGISTERED, None
        except Exception as exc:
            if not _is_conditional_failure(exc):
                raise
            row = self.get(system_id=system_id, external_ref=external_ref)
            if row is None:
                # The row vanished between the failed condition and the read
                # (TTL expiry mid-flight): retry the registration once.
                return self.register_pending(
                    system_id=system_id,
                    external_ref=external_ref,
                    caller=caller,
                    mode=mode,
                    operation=operation,
                    callback_id=callback_id,
                )
            state = row.get("state")
            if state == STATE_AUDIT_ONLY:
                return RegistrationOutcome.ADOPT_AUDIT, row
            return RegistrationOutcome.DUPLICATE, row

    def adopt_audit(
        self,
        *,
        system_id: str,
        external_ref: str,
        caller: str,
        mode: str,
        callback_id: str | None = None,
    ) -> bool:
        """Move an ``audit-only`` row to ``completed`` for the adopting
        caller (§4.3 late registration): the stored result/confirmedAt stay;
        caller/mode/callbackId + a fresh ``confirmationId`` are recorded.
        Returns False when the row changed concurrently (the caller's
        registration retry re-reads)."""
        now = self._clock()
        expression = (
            "SET #state = :completed, caller = :caller, #mode = :mode, "
            "confirmationId = :confirmationId, delivered = :false, "
            "nextAttemptAt = :now, updatedAt = :updatedAt"
        )
        values: dict[str, Any] = {
            ":completed": STATE_COMPLETED,
            ":caller": caller,
            ":mode": mode,
            ":confirmationId": self._uuid(),
            ":false": False,
            ":now": int(now),
            ":updatedAt": _iso(now),
            ":audit": STATE_AUDIT_ONLY,
        }
        if callback_id is not None:
            expression += ", callbackId = :callbackId"
            values[":callbackId"] = callback_id
        try:
            self._table.update_item(
                Key={"pk": self.pk(system_id, external_ref)},
                ConditionExpression="#state = :audit",
                ExpressionAttributeNames={"#state": "state", "#mode": "mode"},
                ExpressionAttributeValues=values,
                UpdateExpression=expression,
            )
            return True
        except Exception as exc:
            if _is_conditional_failure(exc):
                return False
            raise

    # -- completion (receiver / poll) ------------------------------------------
    def complete(
        self,
        *,
        system_id: str,
        external_ref: str,
        result: dict[str, Any],
    ) -> tuple[CompletionOutcome, dict[str, Any] | None]:
        """The §4.1 state machine — the exactly-once point.

        - ``pending`` → conditional ``UpdateItem`` (``state = :pending``)
          recording ``result``/``confirmedAt``/``confirmationId``/
          ``delivered=false``/``nextAttemptAt=now`` → ``(COMPLETED, row)``;
        - ``completed`` → ``(DUPLICATE, row)`` no-op;
        - ``audit-only`` → ``(DUPLICATE, row)`` (already stored for audit);
        - missing → conditional ``PutItem`` ``audit-only`` →
          ``(STORED_FOR_AUDIT, row)`` (answered 202).

        The bounded re-read loop closes the GetItem-vs-write races: a
        concurrent completion makes the conditional write fail, and the
        retry re-reads the winner's state (``completed`` → DUPLICATE).
        """
        for _ in range(_MAX_ATTEMPTS):
            row = self.get(system_id=system_id, external_ref=external_ref)
            if row is not None:
                if row.get("state") == STATE_PENDING:
                    if self._try_complete_pending(
                        system_id=system_id, external_ref=external_ref, result=result
                    ):
                        return CompletionOutcome.COMPLETED, self.get(
                            system_id=system_id, external_ref=external_ref
                        )
                    continue  # lost the race — re-read and classify
                return CompletionOutcome.DUPLICATE, row
            if self._try_store_audit(
                system_id=system_id, external_ref=external_ref, result=result
            ):
                return CompletionOutcome.STORED_FOR_AUDIT, self.get(
                    system_id=system_id, external_ref=external_ref
                )
            continue  # a row appeared meanwhile — re-read and classify
        # Bounded loop exhausted: classify deterministically from the row.
        row = self.get(system_id=system_id, external_ref=external_ref)
        return CompletionOutcome.DUPLICATE, row

    def _try_complete_pending(
        self, *, system_id: str, external_ref: str, result: dict[str, Any]
    ) -> bool:
        """The conditional completion write — True when this call won."""
        now = self._clock()
        try:
            self._table.update_item(
                Key={"pk": self.pk(system_id, external_ref)},
                ConditionExpression="#state = :pending",
                ExpressionAttributeNames={"#state": "state", "#result": "result"},
                ExpressionAttributeValues={
                    ":pending": STATE_PENDING,
                    ":completed": STATE_COMPLETED,
                    ":result": _ddb_safe(result),
                    ":confirmedAt": _iso(now),
                    ":confirmationId": self._uuid(),
                    ":false": False,
                    ":now": int(now),
                },
                UpdateExpression=(
                    "SET #state = :completed, #result = :result, "
                    "confirmedAt = :confirmedAt, "
                    "confirmationId = :confirmationId, "
                    "delivered = :false, nextAttemptAt = :now"
                ),
            )
            return True
        except Exception as exc:
            if _is_conditional_failure(exc):
                return False
            raise

    def _try_store_audit(
        self, *, system_id: str, external_ref: str, result: dict[str, Any]
    ) -> bool:
        """The audit-only ``PutItem`` (missing row → 202 path)."""
        now = self._clock()
        try:
            self._table.put_item(
                Item={
                    "pk": self.pk(system_id, external_ref),
                    "state": STATE_AUDIT_ONLY,
                    "result": _ddb_safe(result),
                    "confirmedAt": _iso(now),
                    "delivered": False,
                    "deliveryAttempts": 0,
                    "createdAt": _iso(now),
                    "ttl": int(now + self._ttl_days * 86400),
                },
                ConditionExpression="attribute_not_exists(pk)",
            )
            return True
        except Exception as exc:
            if _is_conditional_failure(exc):
                return False
            raise

    # -- delivery (§4.4) ---------------------------------------------------------
    def mark_delivered(self, *, system_id: str, external_ref: str) -> bool:
        """``delivered=true`` after a 2xx caller response (the sweeper skips
        the row afterwards). False when the row is not ``completed``."""
        try:
            self._table.update_item(
                Key={"pk": self.pk(system_id, external_ref)},
                ConditionExpression="#state = :completed",
                ExpressionAttributeNames={"#state": "state"},
                ExpressionAttributeValues={
                    ":completed": STATE_COMPLETED,
                    ":true": True,
                },
                UpdateExpression="SET delivered = :true",
            )
            return True
        except Exception as exc:
            if _is_conditional_failure(exc):
                return False
            raise

    def record_delivery_failure(
        self,
        *,
        system_id: str,
        external_ref: str,
        attempts: int,
        next_attempt_at: float,
    ) -> bool:
        """Leave ``delivered=false`` and move the backoff cursor (the sweeper
        retries; the bounded-backoff computation lives in delivery.py)."""
        try:
            self._table.update_item(
                Key={"pk": self.pk(system_id, external_ref)},
                ConditionExpression="#state = :completed",
                ExpressionAttributeNames={"#state": "state"},
                ExpressionAttributeValues={
                    ":completed": STATE_COMPLETED,
                    ":attempts": attempts,
                    ":next": int(next_attempt_at),
                },
                UpdateExpression=(
                    "SET deliveryAttempts = :attempts, nextAttemptAt = :next"
                ),
            )
            return True
        except Exception as exc:
            if _is_conditional_failure(exc):
                return False
            raise

    def scan_undelivered(self, *, now: float) -> list[dict[str, Any]]:
        """The delivery sweeper's scan (design §2.2): ``state='completed'
        AND delivered=false AND nextAttemptAt<=now``. At showcase volumes
        (≤ 1,000 live rows) a 1-minute-cadence scan is trivial — no GSI."""
        rows: list[dict[str, Any]] = []
        exclusive_start_key: dict[str, Any] | None = None
        while True:
            kwargs: dict[str, Any] = {
                "FilterExpression": (
                    "#state = :state AND delivered = :false AND nextAttemptAt <= :now"
                ),
                "ExpressionAttributeNames": {"#state": "state"},
                "ExpressionAttributeValues": {
                    ":state": STATE_COMPLETED,
                    ":false": False,
                    ":now": int(now),
                },
            }
            if exclusive_start_key is not None:
                kwargs["ExclusiveStartKey"] = exclusive_start_key
            response = self._table.scan(**kwargs)
            for item in response.get("Items", []):
                if isinstance(item, dict):
                    # Decimal → number coercion at the read boundary (BB-DEV-5).
                    rows.append(json_safe(item))
            exclusive_start_key = response.get("LastEvaluatedKey")
            if not exclusive_start_key:
                return rows
