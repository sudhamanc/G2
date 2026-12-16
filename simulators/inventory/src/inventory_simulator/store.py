"""The ``inventory-simulator-state`` DynamoDB store (design §9).

Single on-demand table, PK ``pk`` (S) / SK ``sk`` (S), TTL on ``ttl`` (update
records only — ephemeral run state, 7 days):

| ``pk``                                              | ``sk``        | Contents                          | TTL |
|-----------------------------------------------------|---------------|-----------------------------------|-----|
| ``CONFIG#global``                                   | ``config``    | run config + ``updateCounter``    | —   |
| ``ITEM#<type>#<id>``                                | ``meta``      | the inventory item (TMF shape)    | —   |
| ``ITEMDX#orderitem#<type>#<orderId>#<oi>#<site>``   | ``meta``      | → the item id (order-item index)  | —   |
| ``UPDATE#<updateId>``                               | ``meta``      | the update record                 | 7 d |
| ``UPDATEIDX#orderitem#<type>#<orderId>#<oi>``       | ``<updateId>``| → the update record (history)     | —   |
| ``IDEM#<idempotencyKey>``                           | ``meta``      | the original result               | —   |

**Atomic counter, no OCC:** the update trigger issues ``SET updateCounter =
if_not_exists(updateCounter, :zero) + :one`` with ``ReturnValues = ALL_NEW``
(the CPQ precedent) — concurrent applies cannot lose an increment.

Nobody else reads this table (ephemeral run state per ADR-0008); ``reset``
deletes all rows and restores the seeded default config.
"""

from __future__ import annotations

import time
from decimal import Decimal
from typing import Any

__all__ = ["UPDATE_TTL_SECONDS", "InventorySimulatorStore"]

#: Update records expire 7 days after write (design §9 — ephemeral run state).
UPDATE_TTL_SECONDS = 7 * 24 * 3600

#: The mutable config fields ``PUT /config`` may write (closed payload).
CONFIG_MUTABLE_FIELDS = (
    "scenario",
    "seed",
    "latencyMs",
    "failureRate",
    "callbackDelayMs",
    "completionMode",
    "callbackUrl",
)

#: The update fields the apply path may write.
UPDATE_MUTABLE_FIELDS = (
    "state",
    "responseStatus",
    "response",
    "confirmedAt",
    "callbackDeliveredAt",
    "updatedAt",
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


def _clean_value(value: Any) -> Any:
    """One value for storage: recurse into dicts and lists (TEST-IB-1 — a
    float nested in a list must become Decimal too, or boto3 raises
    ``TypeError: Float types are not supported``) and convert floats."""
    if isinstance(value, dict):
        return _clean(value)
    if isinstance(value, list):
        return [_clean_value(entry) for entry in value]
    if isinstance(value, float):
        return Decimal(str(value))
    return value


def _clean(item: dict[str, Any]) -> dict[str, Any]:
    """Strip ``None`` values recursively (DynamoDB has no null type — absence
    is the null representation; readers use ``.get(...)``) and convert every
    float — nested in dicts and lists alike — to Decimal."""
    cleaned: dict[str, Any] = {}
    for key, value in item.items():
        if value is None:
            continue
        cleaned[key] = _clean_value(value)
    return cleaned


def _characteristic_value(characteristics: Any, name: str) -> str:
    """One named characteristic's value (the read surface's customer filter —
    the ``galaxyCustomerId`` characteristic stamped at apply)."""
    if not isinstance(characteristics, list):
        return ""
    for characteristic in characteristics:
        if isinstance(characteristic, dict) and characteristic.get("name") == name:
            value = characteristic.get("value")
            return str(value) if value is not None else ""
    return ""


def _place_id(item: dict[str, Any]) -> str:
    """The item's ``place`` id (the read surface's site filter; ``place`` is
    a list for product/service and singular for resource)."""
    place = item.get("place")
    if isinstance(place, list) and place and isinstance(place[0], dict):
        return str(place[0].get("id", ""))
    if isinstance(place, dict):
        return str(place.get("id", ""))
    return ""


def _spec_id(specification: Any) -> str:
    """The item's specification ref ``id`` (the read surface's
    ``specificationId`` filter)."""
    if isinstance(specification, dict):
        return str(specification.get("id", ""))
    return ""


class InventorySimulatorStore:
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
    def item_key(inventory_type: str, item_id: str) -> dict[str, str]:
        return {"pk": f"ITEM#{inventory_type}#{item_id}", "sk": "meta"}

    @staticmethod
    def order_item_index_key(
        inventory_type: str, order_id: str, order_item_id: str, site_id: str
    ) -> dict[str, str]:
        return {
            "pk": (
                f"ITEMDX#orderitem#{inventory_type}#{order_id}#{order_item_id}"
                f"#{site_id}"
            ),
            "sk": "meta",
        }

    @staticmethod
    def update_key(update_id: str) -> dict[str, str]:
        return {"pk": f"UPDATE#{update_id}", "sk": "meta"}

    @staticmethod
    def update_history_key(
        inventory_type: str, order_id: str, order_item_id: str, update_id: str
    ) -> dict[str, str]:
        return {
            "pk": f"UPDATEIDX#orderitem#{inventory_type}#{order_id}#{order_item_id}",
            "sk": update_id,
        }

    @staticmethod
    def update_history_prefix(
        inventory_type: str, order_id: str, order_item_id: str
    ) -> str:
        return f"UPDATEIDX#orderitem#{inventory_type}#{order_id}#{order_item_id}"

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
        touching ``updateCounter``); stamps ``updatedAt``. A field set to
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

    def increment_update_counter(self) -> int:
        """The atomic counter: returns the new value."""
        response: dict[str, Any] = self._table.update_item(
            Key=self.config_key(),
            UpdateExpression=(
                "SET updateCounter = if_not_exists(updateCounter, :zero) + :one"
            ),
            ExpressionAttributeValues={":zero": 0, ":one": 1},
            ReturnValues="ALL_NEW",
        )
        item = response.get("Attributes") or {}
        return int(item.get("updateCounter", 1))

    def restore_config(self, defaults: dict[str, Any]) -> None:
        """Put the seeded config item (reset): overwrites, counter back to 0."""
        item = _clean(
            {
                **self.config_key(),
                "entity": "CONFIG",
                **defaults,
                "updateCounter": 0,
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
                        "updateCounter": 0,
                        "updatedAt": _now_iso(),
                    }
                ),
                ConditionExpression="attribute_not_exists(pk)",
            )
        except self._table.meta.client.exceptions.ConditionalCheckFailedException:
            return False
        return True

    # -- inventory items --------------------------------------------------------

    def get_item(self, inventory_type: str, item_id: str) -> dict[str, Any] | None:
        response: dict[str, Any] = self._table.get_item(
            Key=self.item_key(inventory_type, item_id)
        )
        item = response.get("Item")
        return _decode(item) if isinstance(item, dict) else None

    def put_item(self, inventory_type: str, item: dict[str, Any]) -> None:
        self._table.put_item(
            Item=_clean(
                {
                    **self.item_key(inventory_type, str(item["id"])),
                    "entity": "ITEM",
                    **item,
                }
            )
        )

    def get_order_item_index(
        self, inventory_type: str, order_id: str, order_item_id: str, site_id: str
    ) -> str | None:
        response: dict[str, Any] = self._table.get_item(
            Key=self.order_item_index_key(
                inventory_type, order_id, order_item_id, site_id
            )
        )
        item = response.get("Item")
        return (
            str(item["itemId"])
            if isinstance(item, dict) and item.get("itemId")
            else None
        )

    def put_order_item_index(
        self,
        inventory_type: str,
        order_id: str,
        order_item_id: str,
        site_id: str,
        item_id: str,
    ) -> None:
        self._table.put_item(
            Item=_clean(
                {
                    **self.order_item_index_key(
                        inventory_type, order_id, order_item_id, site_id
                    ),
                    "entity": "ITEMDX",
                    "itemId": item_id,
                }
            )
        )

    def held_item_ids(self) -> list[str]:
        """Every held inventory item id, sorted (the seed response's
        ``heldIds`` — contract › SimulatorSeedResult: "all held inventory item
        ids after seeding", the seeded entries and the pre-existing ones)."""
        return sorted(
            str(item["id"]) for item in self._scan_entity("ITEM") if item.get("id")
        )

    def list_items(
        self,
        *,
        inventory_type: str | None = None,
        order_id: str | None = None,
        order_item_id: str | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[list[dict[str, Any]], int]:
        """All inventory items (scan — demo-scale volumes), newest first by
        ``created_at``, with the optional filters applied in code."""
        items = [
            _decode(item)
            for item in self._scan_entity("ITEM")
            if inventory_type is None or item.get("inventoryType") == inventory_type
        ]
        if order_id is not None:
            items = [item for item in items if item.get("orderId") == order_id]
        if order_item_id is not None:
            items = [item for item in items if item.get("orderItemId") == order_item_id]
        items.sort(key=lambda item: str(item.get("createdAt", "")), reverse=True)
        return items[offset : offset + limit], len(items)

    def read_items(
        self,
        inventory_type: str,
        *,
        customer_id: str | None = None,
        site_id: str | None = None,
        specification_id: str | None = None,
        state: str | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[list[dict[str, Any]], int]:
        """The installed-base read surface (add-installed-base-read-and-adopt
        — design › Simulator read surface): the held items of one type,
        filtered in code (scan — demo-scale volumes), side-effect-free and
        idempotent (repeated reads identical, state unchanged).

        Filter semantics (the contract › list{Type}Inventory):

        - ``customerId`` — the held item's customer reference: the
          ``galaxyCustomerId`` characteristic (stamped at apply by the
          adoption/instruction create) or a seeded item's ``customerId``;
        - ``siteId`` — the item's ``place`` id;
        - ``specificationId`` — the type's specification ref ``id``;
        - ``state`` — ``status`` (product) / ``state`` (service) /
          ``usageState`` (resource).

        The filter values are **matched in code** — they never enter the
        DynamoDB key/index construction (TM-17 injection hygiene)."""
        spec_key = {
            "product": "productSpecification",
            "service": "serviceSpecification",
            "resource": "resourceSpecification",
        }[inventory_type]
        state_key = {
            "product": "status",
            "service": "state",
            "resource": "usageState",
        }[inventory_type]
        items = [
            _decode(item)
            for item in self._scan_entity("ITEM")
            if item.get("inventoryType") == inventory_type
        ]
        if customer_id is not None:
            items = [
                item
                for item in items
                if item.get("customerId") == customer_id
                or _characteristic_value(
                    item.get(
                        {
                            "product": "productCharacteristic",
                            "service": "serviceCharacteristic",
                            "resource": "resourceCharacteristic",
                        }[inventory_type]
                    ),
                    "galaxyCustomerId",
                )
                == customer_id
            ]
        if site_id is not None:
            items = [item for item in items if _place_id(item) == site_id]
        if specification_id is not None:
            items = [
                item
                for item in items
                if _spec_id(item.get(spec_key)) == specification_id
            ]
        if state is not None:
            items = [item for item in items if item.get(state_key) == state]
        items.sort(key=lambda item: str(item.get("createdAt", "")))
        return items[offset : offset + limit], len(items)

    # -- update records -----------------------------------------------------------

    def write_update(self, record: dict[str, Any]) -> None:
        """PutItem the update record (with the 7-day TTL) and the history
        index row (SK = the update id — the history query by order item)."""
        now_ms = int(time.time() * 1000)
        self._table.put_item(
            Item=_clean(
                {
                    **self.update_key(str(record["id"])),
                    "entity": "UPDATE",
                    "created_at": now_ms,
                    "ttl": int(time.time()) + UPDATE_TTL_SECONDS,
                    **record,
                }
            )
        )
        self._table.put_item(
            Item=_clean(
                {
                    **self.update_history_key(
                        str(record["inventoryType"]),
                        str(record.get("orderId", "")),
                        str(record.get("orderItemId", "")),
                        str(record["id"]),
                    ),
                    "entity": "UPDATEIDX",
                    "updateId": str(record["id"]),
                }
            )
        )

    def list_updates_for_order_item(
        self, inventory_type: str, order_id: str, order_item_id: str
    ) -> list[dict[str, Any]]:
        """The update records for one order item (the history index query)."""
        prefix = self.update_history_prefix(inventory_type, order_id, order_item_id)
        response: dict[str, Any] = self._table.query(
            KeyConditionExpression="pk = :pk",
            ExpressionAttributeValues={":pk": prefix},
        )
        update_ids = [
            str(item["updateId"])
            for item in _decode(response.get("Items", []))
            if isinstance(item, dict) and item.get("updateId")
        ]
        records = []
        for update_id in update_ids:
            record = self.get_update(update_id)
            if record is not None:
                records.append(record)
        records.sort(key=lambda record: str(record.get("createdAt", "")), reverse=True)
        return records

    def update_update(self, update_id: str, fields: dict[str, Any]) -> None:
        names: dict[str, str] = {}
        values: dict[str, Any] = {}
        expressions: list[str] = []
        for field in UPDATE_MUTABLE_FIELDS:
            if field in fields and fields[field] is not None:
                placeholder = f"#{field}"
                names[placeholder] = field
                values[f":{field}"] = _ddb_value(fields[field])
                expressions.append(f"{placeholder} = :{field}")
        if not expressions:
            return
        self._table.update_item(
            Key=self.update_key(update_id),
            UpdateExpression="SET " + ", ".join(expressions),
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )

    def get_update(self, update_id: str) -> dict[str, Any] | None:
        response: dict[str, Any] = self._table.get_item(Key=self.update_key(update_id))
        item = response.get("Item")
        return _decode(item) if isinstance(item, dict) else None

    def list_updates(
        self,
        *,
        order_id: str | None = None,
        order_item_id: str | None = None,
        state: str | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[list[dict[str, Any]], int]:
        """The update history (scan — demo-scale volumes), newest first."""
        records = [
            _decode(item)
            for item in self._scan_entity("UPDATE")
            if order_id is None or item.get("orderId") == order_id
        ]
        if order_item_id is not None:
            records = [
                record
                for record in records
                if record.get("orderItemId") == order_item_id
            ]
        if state is not None:
            records = [record for record in records if record.get("state") == state]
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
