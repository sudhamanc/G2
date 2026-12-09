"""The ``stub-orders`` dedupe store (design §2b — test fixture).

Single on-demand table, PK ``pk`` (S) / SK ``sk`` (S), TTL 30 days:

| ``pk``                    | ``sk``     | Contents                                          |
|---------------------------|------------|---------------------------------------------------|
| ``IDEM#<idempotencyKey>`` | ``RESULT`` | the original result to replay                     |
| ``EXTERNAL#<externalId>`` | ``ORDER``  | the natural-key record                            |
| ``CANCEL#<cancelId>``     | ``CANCEL`` | a cancellation record                             |

Dedupe lookup order on ``POST /productOrder``: ``IDEM#<key>`` → replay the
original result; else ``EXTERNAL#<ext>`` → replay the original result; else
create the order and write **both** records. Single-writer-per-item writes
mean no OCC retry loop.
"""

from __future__ import annotations

import time
from decimal import Decimal
from typing import Any

__all__ = ["STUB_TTL_SECONDS", "StubOrdersStore"]

#: Stub records expire 30 days after write (design §2b).
STUB_TTL_SECONDS = 30 * 24 * 3600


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


class StubOrdersStore:
    """The stub receiver's dedupe store (one boto3 DynamoDB resource)."""

    def __init__(self, table_name: str, *, resource: Any | None = None) -> None:
        if resource is None:
            import boto3

            resource = boto3.resource("dynamodb")
        self._resource = resource
        self._table = resource.Table(table_name)

    # -- keys ---------------------------------------------------------------

    @staticmethod
    def idem_key(idempotency_key: str) -> dict[str, str]:
        return {"pk": f"IDEM#{idempotency_key}", "sk": "RESULT"}

    @staticmethod
    def external_key(external_id: str) -> dict[str, str]:
        return {"pk": f"EXTERNAL#{external_id}", "sk": "ORDER"}

    @staticmethod
    def cancel_key(cancel_id: str) -> dict[str, str]:
        return {"pk": f"CANCEL#{cancel_id}", "sk": "CANCEL"}

    # -- reads (dedupe lookups) ----------------------------------------------

    def get_idem_result(self, idempotency_key: str) -> dict[str, Any] | None:
        """The original result recorded for an idempotency key, if any."""
        response: dict[str, Any] = self._table.get_item(
            Key=self.idem_key(idempotency_key)
        )
        item = response.get("Item")
        return _decode(item) if isinstance(item, dict) else None

    def get_external_order(self, external_id: str) -> dict[str, Any] | None:
        """The natural-key record for an external id, if any."""
        response: dict[str, Any] = self._table.get_item(
            Key=self.external_key(external_id)
        )
        item = response.get("Item")
        return _decode(item) if isinstance(item, dict) else None

    # -- writes ---------------------------------------------------------------

    def create_order(
        self,
        *,
        order_id: str,
        external_id: str,
        idempotency_key: str,
        response_body: dict[str, Any],
    ) -> None:
        """Create the order and write **both** dedupe records (design §2b)."""
        now = _now_iso()
        ttl = int(time.time()) + STUB_TTL_SECONDS
        self._table.put_item(
            Item=_ddb_value(
                {
                    **self.idem_key(idempotency_key),
                    "responseStatus": 201,
                    "responseBody": response_body,
                    "orderId": order_id,
                    "externalId": external_id,
                    "createdAt": now,
                    "ttl": ttl,
                }
            )
        )
        self._table.put_item(
            Item=_ddb_value(
                {
                    **self.external_key(external_id),
                    "orderId": order_id,
                    "idempotencyKey": idempotency_key,
                    "createdAt": now,
                    "ttl": ttl,
                }
            )
        )

    def record_cancellation(
        self,
        *,
        cancel_id: str,
        product_order_id: str,
        cancellation_reason: str,
        state: str,
    ) -> None:
        """Record a cancellation (stub scope: accepts any order reference)."""
        self._table.put_item(
            Item=_ddb_value(
                {
                    **self.cancel_key(cancel_id),
                    "productOrderId": product_order_id,
                    "cancellationReason": cancellation_reason,
                    "state": state,
                    "createdAt": _now_iso(),
                    "ttl": int(time.time()) + STUB_TTL_SECONDS,
                }
            )
        )
