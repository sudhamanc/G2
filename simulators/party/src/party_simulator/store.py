"""The ``party-simulator-state`` DynamoDB store (design §8 — task 7.1).

Single on-demand table, PK ``pk`` (S) / SK ``sk`` (S), GSI ``gsi1``
(``entity`` + ``created_at`` epoch millis) — the CPQ-simulator store pattern:

| ``pk``               | ``sk``          | ``entity``       | Contents                          |
|----------------------|-----------------|------------------|-----------------------------------|
| ``CONFIG#current``   | ``META``        | ``CONFIG``       | run config (scenario, latency, …) |
| ``SEED#customers``   | ``SEED``        | ``SEED``         | the seeded customer snapshot      |
| ``SEED#partyRoles``  | ``SEED``        | ``SEED``         | the seeded party-role snapshot    |
| ``SEED#billingAccounts`` | ``SEED``    | ``SEED``         | the seeded billing-account snapshot |
| ``CUSTOMER#<id>``    | ``CUSTOMER``    | ``CUSTOMER``     | a live customer record            |
| ``PARTY_ROLE#<id>``  | ``PARTY_ROLE``  | ``PARTY_ROLE``   | a live party-role record          |
| ``BILLING_ACCOUNT#<id>`` | ``BILLING_ACCOUNT`` | ``BILLING_ACCOUNT`` | a live billing-account record |

The ``SEED#*`` snapshots are **never mutated** (the ``stale-data`` serve-seed
source — design §8): mutations (create/rename) update the live records only, so
a customer renamed before the scenario was selected still returns its pre-rename
(seeded) record under ``stale-data``.

Listing queries ``gsi1`` for the entity type; ``offset``/``limit`` are applied
in code (demo-scale volumes). **Reset** deletes all live records and re-creates
the seed snapshots + live records (delete-and-reseed). The seed is an idempotent
get-or-create (never overwrites an existing config or clears live records).
"""

from __future__ import annotations

import time
from typing import Any

__all__ = ["PartySimulatorStore"]

#: The record kinds (the three source-of-truth entity types).
KINDS = ("customers", "partyRoles", "billingAccounts")

#: The DynamoDB entity tag per kind (the GSI sort dimension).
_ENTITY_BY_KIND = {
    "customers": "CUSTOMER",
    "partyRoles": "PARTY_ROLE",
    "billingAccounts": "BILLING_ACCOUNT",
}

#: The pk prefix per kind.
_PREFIX_BY_KIND = {
    "customers": "CUSTOMER",
    "partyRoles": "PARTY_ROLE",
    "billingAccounts": "BILLING_ACCOUNT",
}


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _now_ms() -> int:
    return int(time.time() * 1000)


def _clean(item: dict[str, Any]) -> dict[str, Any]:
    """Drop None values (DynamoDB has no null type — absence is the null
    representation) and convert floats to a storable form."""
    cleaned: dict[str, Any] = {}
    for key, value in item.items():
        if value is None:
            continue
        if isinstance(value, float):
            value = int(value) if value.is_integer() else value
        cleaned[key] = value
    return cleaned


def _decode(item: dict[str, Any] | None) -> dict[str, Any] | None:
    """Decode a DynamoDB item (the resource layer already deserializes; this
    is a pass-through kept for symmetry with the CPQ store)."""
    return item


class PartySimulatorStore:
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
        return {"pk": "CONFIG#current", "sk": "META"}

    @staticmethod
    def seed_key(kind: str) -> dict[str, str]:
        return {"pk": f"SEED#{kind}", "sk": "SEED"}

    @staticmethod
    def record_key(kind: str, record_id: str) -> dict[str, str]:
        prefix = _PREFIX_BY_KIND[kind]
        return {"pk": f"{prefix}#{record_id}", "sk": prefix}

    # -- config ---------------------------------------------------------------

    def get_config(self) -> dict[str, Any] | None:
        response: dict[str, Any] = self._table.get_item(Key=self.config_key())
        item = response.get("Item")
        return _decode(item) if isinstance(item, dict) else None

    def put_config(self, fields: dict[str, Any]) -> None:
        """Atomic partial update: sets only the given config fields; stamps
        ``updatedAt``. A field set to ``None`` is REMOVEd (DynamoDB has no null
        type — absence is the null representation)."""
        names: dict[str, str] = {"#updatedAt": "updatedAt"}
        values: dict[str, Any] = {":updatedAt": _now_iso()}
        expressions: list[str] = ["#updatedAt = :updatedAt"]
        removals: list[str] = []
        for field in ("scenario", "seed", "latencyMs", "failureRate"):
            if field not in fields:
                continue
            placeholder = f"#{field}"
            names[placeholder] = field
            if fields[field] is None:
                removals.append(placeholder)
                continue
            values[f":{field}"] = fields[field]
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

    def put_config_if_absent(self, defaults: dict[str, Any]) -> bool:
        """Get-or-create the config (seed): False when one already exists."""
        try:
            self._table.put_item(
                Item=_clean(
                    {
                        **self.config_key(),
                        "entity": "CONFIG",
                        **defaults,
                        "updatedAt": _now_iso(),
                    }
                ),
                ConditionExpression="attribute_not_exists(pk)",
            )
        except self._table.meta.client.exceptions.ConditionalCheckFailedException:
            return False
        return True

    def restore_config(self, defaults: dict[str, Any]) -> None:
        """Put the seeded config item (reset): overwrites any existing config."""
        self._table.put_item(
            Item=_clean(
                {
                    **self.config_key(),
                    "entity": "CONFIG",
                    **defaults,
                    "updatedAt": _now_iso(),
                }
            )
        )

    # -- seed snapshots (never mutated — the stale-data serve-seed source) ----

    def get_seed_snapshot(self, kind: str) -> list[dict[str, Any]]:
        response: dict[str, Any] = self._table.get_item(Key=self.seed_key(kind))
        item = response.get("Item")
        if not isinstance(item, dict):
            return []
        records = item.get("records")
        return list(records) if isinstance(records, list) else []

    def put_seed_snapshot_if_absent(
        self, kind: str, records: list[dict[str, Any]]
    ) -> bool:
        """Get-or-create a seed snapshot (seed): never overwrites an existing
        snapshot."""
        try:
            self._table.put_item(
                Item=_clean(
                    {
                        **self.seed_key(kind),
                        "entity": "SEED",
                        "created_at": _now_ms(),
                        "records": records,
                    }
                ),
                ConditionExpression="attribute_not_exists(pk)",
            )
        except self._table.meta.client.exceptions.ConditionalCheckFailedException:
            return False
        return True

    # -- live records ---------------------------------------------------------

    def get_record(self, kind: str, record_id: str) -> dict[str, Any] | None:
        response: dict[str, Any] = self._table.get_item(
            Key=self.record_key(kind, record_id)
        )
        item = response.get("Item")
        return _decode(item) if isinstance(item, dict) else None

    def put_record(self, kind: str, record: dict[str, Any]) -> None:
        """Put a live record (create or rename). Carries the GSI sort key
        (``created_at``, epoch millis) — set once on create, preserved on
        update."""
        existing = self.get_record(kind, str(record["id"]))
        created_at = existing.get("created_at") if existing else _now_ms()
        item = _clean(
            {
                **self.record_key(kind, str(record["id"])),
                "entity": _ENTITY_BY_KIND[kind],
                "created_at": created_at,
                **record,
            }
        )
        self._table.put_item(Item=item)

    def list_records(self, kind: str) -> list[dict[str, Any]]:
        """All live records of one kind via the GSI (demo-scale volumes)."""
        entity = _ENTITY_BY_KIND[kind]
        items: list[dict[str, Any]] = []
        kwargs: dict[str, Any] = {
            "IndexName": "gsi1",
            "KeyConditionExpression": "#entity = :entity",
            "ExpressionAttributeNames": {"#entity": "entity"},
            "ExpressionAttributeValues": {":entity": entity},
        }
        while True:
            response: dict[str, Any] = self._table.query(**kwargs)
            decoded = [_decode(item) for item in response.get("Items", [])]
            items.extend(record for record in decoded if record is not None)
            if "LastEvaluatedKey" not in response:
                break
            kwargs["ExclusiveStartKey"] = response["LastEvaluatedKey"]
        return items

    def delete_all_records(self) -> int:
        """Delete every live record (reset). Returns the count deleted."""
        deleted = 0
        for kind in KINDS:
            for record in self.list_records(kind):
                self._table.delete_item(Key=self.record_key(kind, str(record["id"])))
                deleted += 1
        return deleted

    def count_records(self) -> int:
        return sum(len(self.list_records(kind)) for kind in KINDS)
