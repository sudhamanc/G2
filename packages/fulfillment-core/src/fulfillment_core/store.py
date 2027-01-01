"""The simulator-state DynamoDB store (design §2 — tasks 2.1, 2.2).

One simulator-owned single table per system (``cosmos-simulator-state`` /
``oso-simulator-state``; ADR-0008 decision 2 — on-demand, PK ``pk`` / SK
``sk`` STRING, TTL ``ttl``, GSI1 ``records-by-time``, GSI2 ``callbacks-due``).
**No DSQL** — ephemeral, single-reader, resettable state no other component
reads; conditional writes are the concurrency control (there is no DSQL OCC
in this change).

Item families (design §2):

| Item            | pk                     | sk           | TTL                    |
|-----------------|------------------------|--------------|------------------------|
| Config          | ``CONFIG``             | ``global``   | —                      |
| Work type       | ``WORKTYPE``           | ``<name>``   | —                      |
| Scenario        | ``SCENARIO``           | ``<name>``   | —                      |
| Work            | ``WORK#<workId>``      | ``WORK``     | ``acceptedAt`` + 30 d  |
| Work index      | ``WORKIDX#<oiRef>``    | ``<workId>`` | mirrors the work's TTL |
| Work record     | ``RECORD#<recordId>``  | ``RECORD``   | ``createdAt`` + 30 d   |
| Idempotency     | ``IDEM#<key>``         | ``IDEM``     | ``createdAt`` + 30 d   |
| Fail-first      | ``FAILSEEN#<key>``     | ``SEEN``     | ``firstSeenAt`` + 30 d |

GSIs: **GSI1 ``records-by-time``** (``GSI1PK="RECORDS"``, ``GSI1SK`` =
zero-padded 13-digit epoch ms ``#recordId``; ``ScanIndexForward=false`` for
newest-first pages) and **GSI2 ``callbacks-due``** (``GSI2PK="CALLBACKS"``,
``GSI2SK`` = zero-padded ``callbackDueAt`` epoch ms; keys written at accept,
**removed by the delivery mark** when ``callbackState`` leaves ``scheduled``
— the backstop scan is exactly "due and undelivered").

The four conditional-write guards (design §2 — DynamoDB's concurrency
control): (1) the accept ``TransactWriteItems`` (conditional ``IDEM#`` put +
work/record/index writes + counter increment — one winner per key; the loser
re-reads ``IDEM#`` and replays); (2) the delivery mark (``callbackState =
:scheduled`` condition); (3) the attempt increment (same condition, bounded);
(4) cancellation (``attribute_not_exists(cancelledAt)``; settled work is a
409 **before any write** — the handler materializes first).
"""

from __future__ import annotations

import time
from decimal import Decimal
from typing import Any

from botocore.exceptions import ClientError

__all__ = [
    "RUN_ITEM_PREFIXES",
    "RUN_ITEM_TTL_SECONDS",
    "FulfillmentStore",
    "config_key",
    "epoch_ms_now",
    "failseen_key",
    "idem_key",
    "padded_ms",
    "record_key",
    "scenario_key",
    "to_iso",
    "ttl_seconds",
    "work_index_key",
    "work_key",
    "worktype_key",
]

#: Run items (work, index, record, idempotency, sighting) expire 30 days
#: after write (design §2 — NFR: <= 10 000 records retained; TTL + reset
#: bounds the table). Config / work types / scenarios never expire.
RUN_ITEM_TTL_SECONDS = 30 * 24 * 3600

#: The run-item pk prefixes ``POST /reset`` deletes (design §7).
RUN_ITEM_PREFIXES: tuple[str, ...] = (
    "WORK#",
    "WORKIDX#",
    "RECORD#",
    "IDEM#",
    "FAILSEEN#",
)


# ---------------------------------------------------------------------------
# Keys and value encoding
# ---------------------------------------------------------------------------


def padded_ms(epoch_ms: int) -> str:
    """Zero-padded 13-digit epoch millis (lexicographic = numeric at fixed
    width — the GSI sort keys, design §2)."""
    return f"{epoch_ms:013d}"


def config_key() -> dict[str, str]:
    return {"pk": "CONFIG", "sk": "global"}


def worktype_key(name: str) -> dict[str, str]:
    return {"pk": "WORKTYPE", "sk": name}


def scenario_key(name: str) -> dict[str, str]:
    return {"pk": "SCENARIO", "sk": name}


def work_key(work_id: str) -> dict[str, str]:
    return {"pk": f"WORK#{work_id}", "sk": "WORK"}


def work_index_key(order_item_ref: str, work_id: str) -> dict[str, str]:
    return {"pk": f"WORKIDX#{order_item_ref}", "sk": work_id}


def record_key(record_id: str) -> dict[str, str]:
    return {"pk": f"RECORD#{record_id}", "sk": "RECORD"}


def idem_key(idempotency_key: str) -> dict[str, str]:
    return {"pk": f"IDEM#{idempotency_key}", "sk": "IDEM"}


def failseen_key(idempotency_key: str) -> dict[str, str]:
    return {"pk": f"FAILSEEN#{idempotency_key}", "sk": "SEEN"}


def _ddb_value(value: Any) -> Any:
    """One value for DynamoDB: floats become Decimal (no float type there)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, dict):
        return {key: _ddb_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_ddb_value(item) for item in value]
    return value


def _decode(value: Any) -> Any:
    """The inverse of :func:`_ddb_value` on read (Decimal → int/float)."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {key: _decode(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_decode(item) for item in value]
    return value


def _clean(item: dict[str, Any]) -> dict[str, Any]:
    """Strip ``None`` values recursively (DynamoDB has no null type — absence
    is the null representation; readers use ``.get(...)``)."""
    cleaned: dict[str, Any] = {}
    for key, value in item.items():
        if value is None:
            continue
        if isinstance(value, bool):
            cleaned[key] = value
        elif isinstance(value, float):
            cleaned[key] = Decimal(str(value))
        elif isinstance(value, dict):
            cleaned[key] = _clean(value)
        elif isinstance(value, list):
            cleaned[key] = [
                _clean(entry) if isinstance(entry, dict) else entry for entry in value
            ]
        else:
            cleaned[key] = value
    return cleaned


def epoch_ms_now() -> int:
    return int(time.time() * 1000)


def to_iso(epoch_ms: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch_ms / 1000))


def ttl_seconds(created_at_ms: int) -> int:
    return created_at_ms // 1000 + RUN_ITEM_TTL_SECONDS


def _is_conditional_failure(exc: ClientError) -> bool:
    return bool(
        exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"
    )


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------


class FulfillmentStore:
    """The simulator's run-state store (one boto3 DynamoDB resource)."""

    def __init__(self, table_name: str, *, resource: Any | None = None) -> None:
        if resource is None:
            import boto3

            resource = boto3.resource("dynamodb")
        self._resource = resource
        self._table = resource.Table(table_name)

    @property
    def table_name(self) -> str:
        return str(self._table.table_name)

    # -- low-level ----------------------------------------------------------

    def _get(self, key: dict[str, str]) -> dict[str, Any] | None:
        response = self._table.get_item(Key=key)
        item = response.get("Item")
        return _decode(item) if item else None

    def _put(self, item: dict[str, Any]) -> None:
        self._table.put_item(Item=_clean(_ddb_value(item)))

    # -- config -------------------------------------------------------------

    def get_config(self) -> dict[str, Any] | None:
        return self._get(config_key())

    def put_config_if_absent(self, config: dict[str, Any]) -> bool:
        """Get-or-create (the deploy seed): ``CONFIG#global`` created **only
        if absent** — a redeploy never wipes an operator's configuration
        (design §7). Returns whether the config was created."""
        item = _clean(_ddb_value({**config_key(), **config}))
        try:
            self._table.put_item(
                Item=item, ConditionExpression="attribute_not_exists(pk)"
            )
        except ClientError as exc:
            if _is_conditional_failure(exc):
                return False
            raise
        return True

    def update_config(self, updates: dict[str, Any]) -> None:
        """Apply exactly the validated set in a single ``UpdateItem``
        (atomic, all-or-nothing — design §8). A ``None`` value is a REMOVE
        (``callbackUrl: null`` clears it — DynamoDB has no null type)."""
        if not updates:
            return
        set_keys = [key for key, value in updates.items() if value is not None]
        remove_keys = [key for key, value in updates.items() if value is None]
        clauses: list[str] = []
        names: dict[str, str] = {}
        values: dict[str, Any] = {}
        if set_keys:
            clauses.append("SET " + ", ".join(f"#{key} = :{key}" for key in set_keys))
            for key in set_keys:
                names[f"#{key}"] = key
                values[f":{key}"] = _ddb_value(updates[key])
        if remove_keys:
            clauses.append("REMOVE " + ", ".join(f"#{key}" for key in remove_keys))
            for key in remove_keys:
                names[f"#{key}"] = key
        kwargs: dict[str, Any] = {
            "Key": config_key(),
            # Clauses are separated by a space: DynamoDB refuses "SET ..., REMOVE ...".
            "UpdateExpression": " ".join(clauses),
            "ExpressionAttributeNames": names,
        }
        if values:
            kwargs["ExpressionAttributeValues"] = _clean(values)
        self._table.update_item(**kwargs)

    # -- work types / scenarios (seeded definitions) -------------------------

    def get_worktype(self, name: str) -> dict[str, Any] | None:
        return self._get(worktype_key(name))

    def list_worktypes(self) -> list[dict[str, Any]]:
        response = self._table.query(
            KeyConditionExpression="#p = :p",
            ExpressionAttributeNames={"#p": "pk"},
            ExpressionAttributeValues={":p": "WORKTYPE"},
        )
        return [_decode(item) for item in response.get("Items", [])]

    def put_worktype(self, definition: dict[str, Any]) -> None:
        self._put({**worktype_key(definition["name"]), **definition})

    def get_scenario(self, name: str) -> dict[str, Any] | None:
        return self._get(scenario_key(name))

    def list_scenarios(self) -> list[dict[str, Any]]:
        response = self._table.query(
            KeyConditionExpression="#p = :p",
            ExpressionAttributeNames={"#p": "pk"},
            ExpressionAttributeValues={":p": "SCENARIO"},
        )
        return [_decode(item) for item in response.get("Items", [])]

    def put_scenario(self, definition: dict[str, Any]) -> None:
        self._put({**scenario_key(definition["name"]), **definition})

    # -- work / record / idempotency reads -----------------------------------

    def get_work(self, work_id: str) -> dict[str, Any] | None:
        return self._get(work_key(work_id))

    def get_record(self, record_id: str) -> dict[str, Any] | None:
        return self._get(record_key(record_id))

    def get_idem(self, key: str) -> dict[str, Any] | None:
        return self._get(idem_key(key))

    def get_failseen(self, key: str) -> dict[str, Any] | None:
        return self._get(failseen_key(key))

    def put_idem(self, item: dict[str, Any]) -> None:
        """Write an ``IDEM#`` record (the cancellation path — the accept path
        writes it inside the transaction)."""
        self._put(item)

    def put_failseen(self, key: str, scenario: str, now_ms: int) -> None:
        self._put(
            {
                **failseen_key(key),
                "scenario": scenario,
                "firstSeenAt": now_ms,
                "ttl": ttl_seconds(now_ms),
            }
        )

    def query_order_item_works(self, order_item_ref: str) -> list[dict[str, Any]]:
        """The per-order-item directory (``WORKIDX#`` — termination/amend
        resolution and listing by ``orderItemRef``, design §2)."""
        response = self._table.query(
            KeyConditionExpression="#p = :p",
            ExpressionAttributeNames={"#p": "pk"},
            ExpressionAttributeValues={":p": f"WORKIDX#{order_item_ref}"},
        )
        return [_decode(item) for item in response.get("Items", [])]

    # -- the accept transaction (guard 1) ------------------------------------

    def increment_call_counter(self) -> int:
        """Atomically increment ``callCounter`` (gate 4 — incremented per
        data-plane call after auth, inside the ``CONFIG`` item, **before**
        the failure-rate overlay's draw; a rejected call therefore never
        re-draws the same value — the platform's same-key retry re-draws at
        the next counter value and proceeds). Returns the new value."""
        response = self._table.update_item(
            Key=config_key(),
            UpdateExpression="SET callCounter = if_not_exists(callCounter, :zero) + :one",
            ExpressionAttributeValues=_clean({":zero": 0, ":one": 1}),
            ReturnValues="ALL_NEW",
        )
        attributes = _decode(response.get("Attributes") or {})
        return int(attributes.get("callCounter") or 1)

    def transact_accept(
        self,
        *,
        work_item: dict[str, Any],
        record_item: dict[str, Any],
        index_item: dict[str, Any],
        idem_item: dict[str, Any],
    ) -> None:
        """The accept ``TransactWriteItems`` (design §2 guard 1): conditional
        ``IDEM#`` put (``attribute_not_exists(pk)``) **plus** the ``WORK#``,
        ``RECORD#``, ``WORKIDX#`` writes and the ``CONFIG`` ``workCounter``
        increment (the accepted-work counter; ``callCounter`` was already
        incremented at gate 4). One winner per key by construction; a losing
        concurrent same-key accept gets ``ConditionalCheckFailedException``
        (the caller re-reads ``IDEM#`` and replays the stored original
        response). The transaction commits **before** the ``timeout``
        scenario's hold.

        Raises :class:`botocore.exceptions.ClientError` with code
        ``ConditionalCheckFailedException`` when the key was taken.
        """
        counter_sets = ["workCounter = if_not_exists(workCounter, :zero) + :one"]
        transact_items: list[dict[str, Any]] = [
            {
                "Put": {
                    "TableName": self._table.table_name,
                    "Item": _clean(_ddb_value(idem_item)),
                    "ConditionExpression": "attribute_not_exists(pk)",
                }
            },
            {
                "Put": {
                    "TableName": self._table.table_name,
                    "Item": _clean(_ddb_value(work_item)),
                }
            },
            {
                "Put": {
                    "TableName": self._table.table_name,
                    "Item": _clean(_ddb_value(record_item)),
                }
            },
            {
                "Put": {
                    "TableName": self._table.table_name,
                    "Item": _clean(_ddb_value(index_item)),
                }
            },
            {
                "Update": {
                    "TableName": self._table.table_name,
                    "Key": config_key(),
                    "UpdateExpression": "SET " + ", ".join(counter_sets),
                    "ExpressionAttributeValues": _clean({":zero": 0, ":one": 1}),
                }
            },
        ]
        self._resource.meta.client.transact_write_items(TransactItems=transact_items)

    # -- the delivery guards (2 and 3) ---------------------------------------

    def mark_callback_state(
        self,
        work_id: str,
        state: str,
        *,
        attempts: int | None = None,
        last_outcome: str | None = None,
        delivered: bool = False,
        now_ms: int | None = None,
    ) -> bool:
        """The conditional delivery mark (design §2 guards 2 and 3).

        ``UpdateItem`` on the work with ``callbackState = :scheduled``
        condition: sets the delivery state, removes the GSI2 keys when the
        state leaves ``scheduled`` (membership is the pending-delivery
        state), and records ``callbackAttempts`` / ``callbackLastOutcome`` /
        ``callbackDeliveredAt``. Fast-lane/backstop overlap: exactly one
        mark wins; the loser's condition fails and this returns ``False``
        (the caller re-reads and no-ops).
        """
        now = now_ms if now_ms is not None else epoch_ms_now()
        names: dict[str, str] = {"#state": "callbackState"}
        # ``:scheduled`` is the ConditionExpression's value (the guard's
        # precondition — the state must still be ``scheduled``).
        values: dict[str, Any] = {
            ":state": state,
            ":now": now,
            ":scheduled": "scheduled",
        }
        set_clauses = ["#state = :state", "updatedAt = :now"]
        if attempts is not None:
            set_clauses.append("callbackAttempts = :attempts")
            values[":attempts"] = attempts
        if last_outcome is not None:
            set_clauses.append("callbackLastOutcome = :outcome")
            values[":outcome"] = last_outcome
        if delivered:
            set_clauses.append("callbackDeliveredAt = :now")
        expression = "SET " + ", ".join(set_clauses)
        if state != "scheduled":
            # The delivery mark removes the GSI2 keys — membership is the
            # pending-delivery state (design §2).
            expression += " REMOVE GSI2PK, GSI2SK"
        try:
            self._table.update_item(
                Key=work_key(work_id),
                UpdateExpression=expression,
                ConditionExpression="callbackState = :scheduled",
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=_clean(values),
            )
        except ClientError as exc:
            if _is_conditional_failure(exc):
                return False
            raise
        return True

    def suppress_callback(self, work_id: str, now_ms: int) -> bool:
        """Move ``callbackState`` to ``suppressed`` (cancellation, or a null
        ``callbackUrl`` at delivery time), removing the GSI2 keys — the
        delayed fast-lane message, if any, surfaces later and no-ops
        (design §2 guard 4, §5)."""
        return self.mark_callback_state(work_id, "suppressed", now_ms=now_ms)

    # -- cancellation (guard 4) ------------------------------------------------

    def cancel_work(self, work_id: str, cancelled_at_ms: int) -> bool:
        """The conditional cancellation update (design §2 guard 4):
        ``attribute_not_exists(cancelledAt)`` sets ``cancelledAt``, moves
        ``callbackState`` to ``suppressed`` (removing the GSI2 keys). A lost
        concurrent-cancel race returns ``False`` (the work is already
        cancelled → the handler answers 409). The settled-work 409 check
        happens **before any write** in the handler (materialize first)."""
        try:
            self._table.update_item(
                Key=work_key(work_id),
                UpdateExpression=(
                    "SET cancelledAt = :cancelled, callbackState = :suppressed, "
                    "updatedAt = :now REMOVE GSI2PK, GSI2SK"
                ),
                ConditionExpression="attribute_not_exists(cancelledAt)",
                ExpressionAttributeValues=_clean(
                    {
                        ":cancelled": cancelled_at_ms,
                        ":suppressed": "suppressed",
                        ":now": cancelled_at_ms,
                    }
                ),
            )
        except ClientError as exc:
            if _is_conditional_failure(exc):
                return False
            raise
        return True

    # -- record updates ---------------------------------------------------------

    def update_record(self, record_id: str, updates: dict[str, Any]) -> None:
        """Update the history record (delivery results, status refreshes —
        design §6: the record's stored ``status`` is refreshed at terminal
        writes: delivery mark, cancellation, failure)."""
        if not updates:
            return
        expression = "SET " + ", ".join(f"#{key} = :{key}" for key in updates)
        names = {f"#{key}": key for key in updates}
        values = {f":{key}": _ddb_value(value) for key, value in updates.items()}
        self._table.update_item(
            Key=record_key(record_id),
            UpdateExpression=expression,
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=_clean(values),
        )

    def put_record(self, record_item: dict[str, Any]) -> None:
        self._put(record_item)

    # -- GSI queries -------------------------------------------------------------

    def query_records(
        self,
        *,
        filters: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """The ``workRecords`` collection, newest-first (GSI1
        ``records-by-time``, ``ScanIndexForward=false``; filters are
        FilterExpressions on the query — design §2; paging and the totals
        headers are applied by the caller — demo scale)."""
        expression = "#g1pk = :g1pk"
        names: dict[str, str] = {"#g1pk": "GSI1PK"}
        values: dict[str, Any] = {":g1pk": "RECORDS"}
        filter_expressions: list[str] = []
        for key, value in sorted((filters or {}).items()):
            names[f"#{key}"] = key
            values[f":{key}"] = value
            filter_expressions.append(f"#{key} = :{key}")
        kwargs: dict[str, Any] = {
            "IndexName": "records-by-time",
            "KeyConditionExpression": expression,
            "ExpressionAttributeNames": names,
            "ExpressionAttributeValues": _clean(values),
            "ScanIndexForward": False,
        }
        if filter_expressions:
            kwargs["FilterExpression"] = " AND ".join(filter_expressions)
        response = self._table.query(**kwargs)
        return [_decode(item) for item in response.get("Items", [])]

    def query_callbacks_due(self, now_ms: int) -> list[dict[str, Any]]:
        """The backstop scan (design §5): ``GSI2PK="CALLBACKS" AND GSI2SK <
        <now padded>`` — every due-and-undelivered work of ANY delay size,
        including enqueue losses and redelivery exhaustion."""
        response = self._table.query(
            IndexName="callbacks-due",
            KeyConditionExpression="#g1pk = :g1pk AND #g2sk < :now",
            ExpressionAttributeNames={"#g1pk": "GSI2PK", "#g2sk": "GSI2SK"},
            ExpressionAttributeValues={":g1pk": "CALLBACKS", ":now": padded_ms(now_ms)},
        )
        return [_decode(item) for item in response.get("Items", [])]

    def scan_works(self) -> list[dict[str, Any]]:
        """The ``WORK#`` items (demo scale — bounded by TTL + reset; the
        listing materializes per item, then filters/paginates — design §6)."""
        response = self._table.scan(
            FilterExpression="begins_with(#p, :pre)",
            ExpressionAttributeNames={"#p": "pk"},
            ExpressionAttributeValues={":pre": "WORK#"},
        )
        return [_decode(item) for item in response.get("Items", [])]

    # -- reset (design §7) ----------------------------------------------------------

    def scan_run_item_keys(self) -> list[dict[str, str]]:
        """Scan the table (demo scale — <= 10 000 items) filtering the run-item
        pk prefixes; returns the deletable keys (the state spans many
        partition keys, so a single-pk Query cannot enumerate them — the
        NRM/inventory precedent)."""
        keys: list[dict[str, str]] = []
        expressions: list[str] = []
        names: dict[str, str] = {}
        values: dict[str, Any] = {}
        for index, prefix in enumerate(RUN_ITEM_PREFIXES):
            names[f"#p{index}"] = "pk"
            values[f":pre{index}"] = prefix
            expressions.append(f"begins_with(#p{index}, :pre{index})")
        exclusive_start_key: dict[str, Any] | None = None
        while True:
            kwargs: dict[str, Any] = {
                "FilterExpression": " OR ".join(expressions),
                "ExpressionAttributeNames": names,
                "ExpressionAttributeValues": values,
                "ProjectionExpression": "pk, sk",
            }
            if exclusive_start_key:
                kwargs["ExclusiveStartKey"] = exclusive_start_key
            response = self._table.scan(**kwargs)
            for item in response.get("Items", []):
                keys.append({"pk": str(item["pk"]), "sk": str(item["sk"])})
            exclusive_start_key = response.get("LastEvaluatedKey")
            if not exclusive_start_key:
                return keys

    def delete_run_items(self, keys: list[dict[str, str]]) -> int:
        """``BatchWriteItem`` deletes in chunks of 25 (the NRM/inventory
        precedent)."""
        deleted = 0
        for start in range(0, len(keys), 25):
            chunk = keys[start : start + 25]
            self._resource.meta.client.batch_write_item(
                RequestItems={
                    self._table.table_name: [
                        {"DeleteRequest": {"Key": key}} for key in chunk
                    ]
                }
            )
            deleted += len(chunk)
        return deleted
