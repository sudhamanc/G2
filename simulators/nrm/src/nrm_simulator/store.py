"""The ``nrm-simulator-state`` DynamoDB store (design §9.3 — task 7.1).

Single on-demand table, PK ``pk`` (S) / SK ``sk`` (S), TTL on ``ttl``
(``CHARGE#``/``RECORD#`` rows only — ephemeral run state, 7 days):

| ``pk``                                        | ``sk``        | Contents                          | TTL |
|-----------------------------------------------|---------------|-----------------------------------|-----|
| ``CONFIG#global``                             | ``config``    | run config + ``chargeCounter``    | —   |
| ``ACCOUNT#<id>``                              | ``meta``      | the seeded billing account        | —   |
| ``CHARGE#<chargeId>``                         | ``meta``      | the charge (status, refs, times)  | 7 d |
| ``CHARGEIDX#orderitem#<orderItemRef>``        | ``<chargeId>``| → the charge (order-item index)   | —   |
| ``RECORD#<recordId>``                         | ``meta``      | the charge-history record         | 7 d |
| ``IDEM#<idempotencyKey>``                     | ``meta``      | the original result               | —   |

**Atomic counter, no OCC:** the charge-start path issues ``SET chargeCounter =
if_not_exists(chargeCounter, :zero) + :one`` with ``ReturnValues = ALL_NEW``
(the CPQ precedent) — concurrent applies cannot lose an increment.

Nobody else reads this table (ephemeral run state per ADR-0008); ``reset``
deletes all rows and restores the seeded default config + accounts.
"""

from __future__ import annotations

import time
from decimal import Decimal
from typing import Any

__all__ = ["CHARGE_TTL_SECONDS", "NrmSimulatorStore"]

#: Charge + record rows expire 7 days after write (design §9.3 — ephemeral
#: run state).
CHARGE_TTL_SECONDS = 7 * 24 * 3600

#: The mutable config fields ``PUT /config`` may write (closed payload).
CONFIG_MUTABLE_FIELDS = (
    "scenario",
    "seed",
    "latencyMs",
    "failureRate",
    "callbackDelayMs",
    "callbackUrl",
)


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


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


class NrmSimulatorStore:
    """The simulator's run-state store (one boto3 DynamoDB resource)."""

    def __init__(self, table_name: str, *, resource: Any | None = None) -> None:
        if resource is None:
            import boto3

            resource = boto3.resource("dynamodb")
        self._resource = resource
        self._table = resource.Table(table_name)

    # -- keys ---------------------------------------------------------------

    @staticmethod
    def config_key() -> dict[str, str]:
        return {"pk": "CONFIG#global", "sk": "config"}

    @staticmethod
    def account_key(account_id: str) -> dict[str, str]:
        return {"pk": f"ACCOUNT#{account_id}", "sk": "meta"}

    @staticmethod
    def charge_key(charge_id: str) -> dict[str, str]:
        return {"pk": f"CHARGE#{charge_id}", "sk": "meta"}

    @staticmethod
    def order_item_index_key(order_item_ref: str, charge_id: str) -> dict[str, str]:
        return {"pk": f"CHARGEIDX#orderitem#{order_item_ref}", "sk": charge_id}

    @staticmethod
    def order_item_index_prefix(order_item_ref: str) -> str:
        return f"CHARGEIDX#orderitem#{order_item_ref}"

    @staticmethod
    def record_key(record_id: str) -> dict[str, str]:
        return {"pk": f"RECORD#{record_id}", "sk": "meta"}

    @staticmethod
    def idempotency_key(key: str) -> dict[str, str]:
        return {"pk": f"IDEM#{key}", "sk": "meta"}

    # -- config ---------------------------------------------------------------

    def get_config(self) -> dict[str, Any] | None:
        response: dict[str, Any] = self._table.get_item(Key=self.config_key())
        item = response.get("Item")
        return _decode(item) if isinstance(item, dict) else None

    def put_config(self, fields: dict[str, Any]) -> None:
        """Atomic partial update: sets only the given config fields (never
        touching ``chargeCounter``); stamps ``updatedAt``. A field set to
        ``None`` is REMOVEd (DynamoDB has no null type)."""
        names: dict[str, str] = {"#updatedAt": "updatedAt"}
        values: dict[str, Any] = {":updatedAt": _now_iso()}
        expressions: list[str] = ["#updatedAt = :updatedAt"]
        removals: list[str] = []
        for field in CONFIG_MUTABLE_FIELDS:
            if field not in fields:
                continue
            placeholder = f"#{field}"
            names[placeholder] = field
            if fields[field] is None:
                removals.append(placeholder)
                continue
            values[f":{field}"] = _ddb_value(fields[field])
            expressions.append(f"{placeholder} = :{field}")
        expression = "SET " + ", ".join(expressions)
        if removals:
            expression += " REMOVE " + ", ".join(removals)
        self._table.update_item(
            Key=self.config_key(),
            UpdateExpression=expression,
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )

    def increment_charge_counter(self) -> int:
        """The atomic counter: returns the new value."""
        response: dict[str, Any] = self._table.update_item(
            Key=self.config_key(),
            UpdateExpression=(
                "SET chargeCounter = if_not_exists(chargeCounter, :zero) + :one"
            ),
            ExpressionAttributeValues={":zero": 0, ":one": 1},
            ReturnValues="ALL_NEW",
        )
        item = response.get("Attributes") or {}
        return int(item.get("chargeCounter", 1))

    def restore_config(self, defaults: dict[str, Any]) -> None:
        """Put the seeded config item (reset): overwrites, counter back to 0."""
        item = _clean(
            {
                **self.config_key(),
                "entity": "CONFIG",
                **defaults,
                "chargeCounter": 0,
                "updatedAt": _now_iso(),
            }
        )
        self._table.put_item(Item=item)

    def put_config_if_absent(self, defaults: dict[str, Any]) -> bool:
        """Get-or-create the config (seed): False when one already exists."""
        try:
            self._table.put_item(
                Item=_clean(
                    {
                        **self.config_key(),
                        "entity": "CONFIG",
                        **defaults,
                        "chargeCounter": 0,
                        "updatedAt": _now_iso(),
                    }
                ),
                ConditionExpression="attribute_not_exists(pk)",
            )
        except self._table.meta.client.exceptions.ConditionalCheckFailedException:
            return False
        return True

    # -- billing accounts ------------------------------------------------------

    def get_account(self, account_id: str) -> dict[str, Any] | None:
        response: dict[str, Any] = self._table.get_item(
            Key=self.account_key(account_id)
        )
        item = response.get("Item")
        return _decode(item) if isinstance(item, dict) else None

    def put_account(self, account: dict[str, Any]) -> None:
        self._table.put_item(
            Item=_clean(
                {
                    **self.account_key(str(account["id"])),
                    "entity": "ACCOUNT",
                    **account,
                }
            )
        )

    def list_accounts(self) -> list[dict[str, Any]]:
        accounts = [_decode(item) for item in self._scan_entity("ACCOUNT")]
        accounts.sort(key=lambda account: str(account.get("id", "")))
        return accounts

    # -- charges ---------------------------------------------------------------

    def get_charge(self, charge_id: str) -> dict[str, Any] | None:
        response: dict[str, Any] = self._table.get_item(Key=self.charge_key(charge_id))
        item = response.get("Item")
        return _decode(item) if isinstance(item, dict) else None

    def put_charge(self, charge: dict[str, Any]) -> None:
        """PutItem the charge (with the 7-day TTL) and the order-item index
        row (SK = the charge id — the duplicate-start guard and the listing
        filter resolve through it)."""
        now_ms = int(time.time() * 1000)
        self._table.put_item(
            Item=_clean(
                {
                    **self.charge_key(str(charge["chargeId"])),
                    "entity": "CHARGE",
                    "created_at": now_ms,
                    "ttl": int(time.time()) + CHARGE_TTL_SECONDS,
                    **charge,
                }
            )
        )
        self._table.put_item(
            Item=_clean(
                {
                    **self.order_item_index_key(
                        str(charge["orderItemRef"]), str(charge["chargeId"])
                    ),
                    "entity": "CHARGEIDX",
                    "chargeId": str(charge["chargeId"]),
                }
            )
        )

    def update_charge(self, charge_id: str, fields: dict[str, Any]) -> None:
        names: dict[str, str] = {}
        values: dict[str, Any] = {}
        expressions: list[str] = []
        for field, value in fields.items():
            if value is None:
                continue
            placeholder = f"#{field}"
            names[placeholder] = field
            values[f":{field}"] = _ddb_value(value)
            expressions.append(f"{placeholder} = :{field}")
        if not expressions:
            return
        self._table.update_item(
            Key=self.charge_key(charge_id),
            UpdateExpression="SET " + ", ".join(expressions),
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )

    def get_order_item_index(self, order_item_ref: str) -> list[str]:
        """The charge ids indexed under one order-item reference (the
        duplicate-start guard resolves through it)."""
        prefix = self.order_item_index_prefix(order_item_ref)
        response: dict[str, Any] = self._table.query(
            KeyConditionExpression="pk = :pk",
            ExpressionAttributeValues={":pk": prefix},
        )
        return [
            str(item["chargeId"])
            for item in _decode(response.get("Items", []))
            if isinstance(item, dict) and item.get("chargeId")
        ]

    def list_charges(
        self,
        *,
        order_item_ref: str | None = None,
        billing_account_id: str | None = None,
        status: str | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[list[dict[str, Any]], int]:
        """All charges (scan — demo-scale volumes), newest first by
        ``createdAt``, with the optional filters applied in code."""
        charges = [
            _decode(item)
            for item in self._scan_entity("CHARGE")
            if order_item_ref is None or item.get("orderItemRef") == order_item_ref
        ]
        if billing_account_id is not None:
            charges = [
                charge
                for charge in charges
                if charge.get("billingAccountId") == billing_account_id
            ]
        if status is not None:
            charges = [charge for charge in charges if charge.get("status") == status]
        charges.sort(key=lambda charge: str(charge.get("createdAt", "")), reverse=True)
        return charges[offset : offset + limit], len(charges)

    # -- charge-history records --------------------------------------------------

    def write_record(self, record: dict[str, Any]) -> None:
        """PutItem the charge-history record (with the 7-day TTL)."""
        self._table.put_item(
            Item=_clean(
                {
                    **self.record_key(str(record["id"])),
                    "entity": "RECORD",
                    "ttl": int(time.time()) + CHARGE_TTL_SECONDS,
                    **record,
                }
            )
        )

    def get_record(self, record_id: str) -> dict[str, Any] | None:
        response: dict[str, Any] = self._table.get_item(Key=self.record_key(record_id))
        item = response.get("Item")
        return _decode(item) if isinstance(item, dict) else None

    def list_records(
        self,
        *,
        kind: str | None = None,
        status: str | None = None,
        order_item_ref: str | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[list[dict[str, Any]], int]:
        """The charge history (scan — demo-scale volumes), newest first."""
        records = [
            _decode(item)
            for item in self._scan_entity("RECORD")
            if kind is None or item.get("kind") == kind
        ]
        if status is not None:
            records = [record for record in records if record.get("status") == status]
        if order_item_ref is not None:
            records = [
                record
                for record in records
                if record.get("orderItemRef") == order_item_ref
            ]
        records.sort(key=lambda record: str(record.get("createdAt", "")), reverse=True)
        return records[offset : offset + limit], len(records)

    # -- idempotency records --------------------------------------------------------

    def get_idempotency_record(self, key: str) -> dict[str, Any] | None:
        response: dict[str, Any] = self._table.get_item(Key=self.idempotency_key(key))
        item = response.get("Item")
        return _decode(item) if isinstance(item, dict) else None

    def put_idempotency_record(self, key: str, *, status: int, body: Any) -> None:
        self._table.put_item(
            Item=_clean(
                {
                    **self.idempotency_key(key),
                    "entity": "IDEM",
                    "status": status,
                    "body": _ddb_value(body),
                }
            )
        )

    # -- reset ---------------------------------------------------------------------

    def _scan_entity(self, entity: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        kwargs: dict[str, Any] = {
            "FilterExpression": "#entity = :entity",
            "ExpressionAttributeNames": {"#entity": "entity"},
            "ExpressionAttributeValues": {":entity": entity},
        }
        while True:
            response: dict[str, Any] = self._table.scan(**kwargs)
            items.extend(response.get("Items", []))
            if "LastEvaluatedKey" not in response:
                return items
            kwargs["ExclusiveStartKey"] = response["LastEvaluatedKey"]

    def delete_all(self) -> int:
        """Reset: delete every row (all entities); returns how many."""
        deleted = 0
        kwargs: dict[str, Any] = {}
        while True:
            response: dict[str, Any] = self._table.scan(**kwargs)
            for item in response.get("Items", []):
                self._table.delete_item(Key={"pk": item["pk"], "sk": item["sk"]})
                deleted += 1
            if "LastEvaluatedKey" not in response:
                return deleted
            kwargs["ExclusiveStartKey"] = response["LastEvaluatedKey"]
