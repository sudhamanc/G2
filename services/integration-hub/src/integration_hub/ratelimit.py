"""Per-system token bucket in DynamoDB (design §3.4, D9).

``galaxy-hub-rate-limit`` — one item per system (pk ``<systemId>``):
``tokens`` (float), ``lastRefill`` (epoch seconds), ``version`` (the OCC
counter). No TTL — the bucket is configuration-shaped state; a stale
bucket refills from ``lastRefill`` on the next call.

Algorithm (read-modify-write with OCC, design §3.4):

1. ``GetItem`` → ``tokens``, ``lastRefill``, ``version`` (missing row →
   initialize ``tokens = burst``, ``lastRefill = now``);
2. ``refilled = min(burst, tokens + (now - lastRefill) * requestsPerSecond)``;
3. ``refilled < 1`` → reject (the service surfaces retryable
   ``rate-limited``; holding a Lambda is wasteful — the caller's durable
   step or the delivery sweeper retries);
4. else ``UpdateItem SET tokens = refilled - 1, lastRefill = now,
   version = version + 1`` with ``ConditionExpression version = :read`` —
   on ``ConditionalCheckFailedException`` retry steps 1–4 **once**; a
   second conflict rejects as ``rate-limited``.

The endpoint is never called beyond the limit (the check precedes the
call); health checks are exempt (design §6) but pass the SSRF guard. At
showcase volumes (≤ 10 systems, trivial call rates) contention is
negligible. The table surface is constructor-injected (the delivered
raw-value pattern over the boto3 resource); moto drives the tests.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from decimal import Decimal
from typing import Any, Protocol

from botocore.exceptions import ClientError

__all__ = ["TokenBucket"]


def _num(value: float) -> Decimal:
    """DynamoDB numbers: boto3's serializer rejects float — Decimal only."""
    return Decimal(str(value))


class RateLimitTable(Protocol):
    """The bound-table surface (boto3 resource Table or a test fake)."""

    def get_item(self, *, Key: dict[str, Any]) -> dict[str, Any]: ...

    def update_item(self, **kwargs: Any) -> dict[str, Any]: ...


def _is_conditional_failure(exc: BaseException) -> bool:
    if isinstance(exc, ClientError):
        error = exc.response.get("Error", {})
        return bool(error.get("Code") == "ConditionalCheckFailedException")
    return type(exc).__name__ == "ConditionalCheckFailedException"


class TokenBucket:
    """The rate-limit token bucket (see the module docstring)."""

    def __init__(
        self, *, table: RateLimitTable, clock: Callable[[], float] = time.time
    ) -> None:
        self._table = table
        self._clock = clock

    def try_acquire(
        self,
        *,
        system_id: str,
        requests_per_second: float,
        burst: int,
    ) -> bool:
        """Consume one token; True when allowed, False when rate-limited.

        One OCC retry on a version conflict; a second conflict rejects
        (retryable ``rate-limited`` — the caller's retry policy owns the
        backoff).
        """
        for _attempt in range(2):
            row = self._table.get_item(Key={"pk": system_id}).get("Item")
            now = self._clock()
            if not isinstance(row, dict):
                # Missing row: initialize the bucket (tokens = burst).
                refilled = float(burst)
                version: int | None = None
            else:
                tokens = float(row.get("tokens", burst))
                last_refill = float(row.get("lastRefill", now))
                version = int(row.get("version", 0))
                refilled = min(
                    float(burst), tokens + (now - last_refill) * requests_per_second
                )
            if refilled < 1:
                return False
            try:
                if version is None:
                    self._table.update_item(
                        Key={"pk": system_id},
                        ConditionExpression="attribute_not_exists(pk)",
                        ExpressionAttributeValues={
                            ":tokens": _num(refilled - 1),
                            ":now": _num(now),
                            ":version": 1,
                        },
                        UpdateExpression=(
                            "SET tokens = :tokens, lastRefill = :now, "
                            "version = :version"
                        ),
                    )
                else:
                    self._table.update_item(
                        Key={"pk": system_id},
                        ConditionExpression="version = :read",
                        ExpressionAttributeValues={
                            ":read": version,
                            ":tokens": _num(refilled - 1),
                            ":now": _num(now),
                            ":bump": 1,
                        },
                        UpdateExpression=(
                            "SET tokens = :tokens, lastRefill = :now, "
                            "version = version + :bump"
                        ),
                    )
                return True
            except Exception as exc:
                if _is_conditional_failure(exc):
                    continue  # retry steps 1–4 once
                raise
        return False  # a second conflict rejects as rate-limited
