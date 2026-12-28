"""DynamoDB access-layer tests (task 2.3, design §2.2/§3.4/§4.1/§4.3).

moto-driven unit tests for the two hub-owned tables:

- **the correlation store** — the §4.1 state machine and the §4.3 race
  close: the exactly-once conditional write (two concurrent completions →
  one wins, the loser re-reads and classifies ``duplicate``), the
  late-registration adoption path (audit-only → adopted → completed),
  duplicate-ref rejection, the TTL attribute and the delivery-sweeper
  primitives (``mark_delivered`` / ``record_delivery_failure`` /
  ``scan_undelivered``);
- **the rate-limit token bucket** — the §3.4 algorithm: refill from
  ``lastRefill``, the ``min(burst)`` cap, rejection below 1, the OCC
  conditional update with exactly one retry, and reject-on-second-conflict.

TM-IH-01/TM-IH-28: the exactly-once invariant is the conditional write —
these tests prove it at the DynamoDB level, not just in the state machine.
"""

from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError

from integration_hub.correlation import (
    CompletionOutcome,
    CorrelationStore,
    RegistrationOutcome,
)
from integration_hub.ratelimit import TokenBucket

REGION = "us-east-2"
CORR_TABLE = "galaxy-hub-callback-correlation-test"
RATE_TABLE = "galaxy-hub-rate-limit-test"

FIXED_NOW = 1_780_000_000.0  # a fixed epoch for deterministic TTL assertions


def _conditional_error() -> ClientError:
    return ClientError(
        {"Error": {"Code": "ConditionalCheckFailedException", "Message": "failed"}},
        "UpdateItem",
    )


class FixedClock:
    """A mutable injectable clock (the rate-limit refill tests move it)."""

    def __init__(self, start: float = FIXED_NOW) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


class RacingTable:
    """Wraps a table and runs a competitor write before the first conditional
    completion — the two-concurrent-completions race at the DynamoDB level."""

    def __init__(self, table: Any, competitor: Any) -> None:
        self._table = table
        self._competitor = competitor
        self._fired = False
        self.update_calls = 0

    def get_item(self, **kwargs: Any) -> dict[str, Any]:
        result: dict[str, Any] = self._table.get_item(**kwargs)
        return result

    def put_item(self, **kwargs: Any) -> dict[str, Any]:
        result: dict[str, Any] = self._table.put_item(**kwargs)
        return result

    def scan(self, **kwargs: Any) -> dict[str, Any]:
        result: dict[str, Any] = self._table.scan(**kwargs)
        return result

    def update_item(self, **kwargs: Any) -> dict[str, Any]:
        self.update_calls += 1
        if not self._fired and kwargs.get("ConditionExpression") == "#state = :pending":
            self._fired = True
            self._competitor()  # the other completion lands first
        result: dict[str, Any] = self._table.update_item(**kwargs)
        return result


class AlwaysConflictTable:
    """Every update_item raises ConditionalCheckFailedException (the
    reject-on-second-conflict leg)."""

    def __init__(self, table: Any) -> None:
        self._table = table
        self.update_calls = 0

    def get_item(self, **kwargs: Any) -> dict[str, Any]:
        result: dict[str, Any] = self._table.get_item(**kwargs)
        return result

    def update_item(self, **kwargs: Any) -> dict[str, Any]:
        self.update_calls += 1
        raise _conditional_error()


@pytest.fixture()
def aws(_moto_aws: Any) -> Iterator[tuple[Any, Any]]:
    import os

    os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
    os.environ.setdefault("AWS_DEFAULT_REGION", REGION)
    client = boto3.client("dynamodb", region_name=REGION)
    for name in (CORR_TABLE, RATE_TABLE):
        try:
            client.delete_table(TableName=name)
        except client.exceptions.ResourceNotFoundException:
            pass
    for name in (CORR_TABLE, RATE_TABLE):
        client.create_table(
            TableName=name,
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
    resource = boto3.resource("dynamodb", region_name=REGION)
    yield resource.Table(CORR_TABLE), resource.Table(RATE_TABLE)


def _store(table: Any, clock: Any = None) -> CorrelationStore:
    return CorrelationStore(table=table, ttl_days=7, clock=clock or (lambda: FIXED_NOW))


# --------------------------------------------------------------------------
# Correlation store — registration
# --------------------------------------------------------------------------


def test_register_pending_creates_the_row_with_ttl(aws: Any) -> None:
    table, _ = aws
    store = _store(table)
    outcome, row = store.register_pending(
        system_id="cosmos",
        external_ref="act-1",
        caller="inventory-sync",
        mode="http",
        operation="activateService",
    )
    assert outcome == RegistrationOutcome.REGISTERED
    assert row is None
    stored = store.get(system_id="cosmos", external_ref="act-1")
    assert stored is not None
    assert stored["pk"] == "cosmos#act-1"
    assert stored["state"] == "pending"
    assert stored["caller"] == "inventory-sync"
    assert stored["mode"] == "http"
    assert stored["ttl"] == int(FIXED_NOW + 7 * 86400)
    assert "callbackId" not in stored


def test_register_pending_stores_callback_id_for_durable_callers(aws: Any) -> None:
    table, _ = aws
    store = _store(table)
    store.register_pending(
        system_id="cosmos",
        external_ref="act-2",
        caller="orchestration",
        mode="durable",
        operation="activateService",
        callback_id="cb-123",
    )
    stored = store.get(system_id="cosmos", external_ref="act-2")
    assert stored is not None
    assert stored["callbackId"] == "cb-123"


def test_duplicate_ref_rejection(aws: Any) -> None:
    """The same external ref cannot register twice while pending, and a
    completed ref never re-registers (§4.3: duplicate-external-ref)."""
    table, _ = aws
    store = _store(table)
    first, _ = store.register_pending(
        system_id="cosmos",
        external_ref="act-1",
        caller="c",
        mode="http",
        operation="op",
    )
    assert first == RegistrationOutcome.REGISTERED
    second, row = store.register_pending(
        system_id="cosmos",
        external_ref="act-1",
        caller="c",
        mode="http",
        operation="op",
    )
    assert second == RegistrationOutcome.DUPLICATE
    assert row is not None and row["state"] == "pending"
    # After completion, registration still rejects (the ref is spent).
    store.complete(system_id="cosmos", external_ref="act-1", result={"data": {}})
    third, row = store.register_pending(
        system_id="cosmos",
        external_ref="act-1",
        caller="c",
        mode="http",
        operation="op",
    )
    assert third == RegistrationOutcome.DUPLICATE
    assert row is not None and row["state"] == "completed"


# --------------------------------------------------------------------------
# Correlation store — the exactly-once conditional write (TM-IH-01)
# --------------------------------------------------------------------------


def test_two_concurrent_completions_one_wins(aws: Any) -> None:
    """The §4.1 exactly-once point: two completions race on the conditional
    ``UpdateItem WHERE state='pending'`` — one wins (COMPLETED), the loser's
    conditional write fails, it re-reads and classifies DUPLICATE. The row
    carries exactly one confirmationId and the winner's result."""
    table, _ = aws
    clock = FixedClock()
    winner_store = _store(table, clock)
    winner_store.register_pending(
        system_id="cosmos",
        external_ref="act-1",
        caller="c",
        mode="http",
        operation="op",
    )

    # The competitor completes through the raw table (a second hub instance).
    competitor = _store(table, clock)

    def competitor_complete() -> None:
        competitor.complete(
            system_id="cosmos", external_ref="act-1", result={"data": {"who": "B"}}
        )

    racing = RacingTable(table, competitor_complete)
    loser = _store(racing, clock)

    loser_outcome, loser_row = loser.complete(
        system_id="cosmos", external_ref="act-1", result={"data": {"who": "A"}}
    )
    assert loser_outcome == CompletionOutcome.DUPLICATE
    assert racing.update_calls >= 1

    stored = table.get_item(Key={"pk": "cosmos#act-1"})["Item"]
    assert stored["state"] == "completed"
    assert stored["result"] == {"data": {"who": "B"}}  # the winner's result
    assert stored["confirmationId"]  # exactly one, generated at completion
    assert stored["delivered"] is False
    assert loser_row is not None and loser_row["state"] == "completed"


def test_sequential_duplicate_completion_is_a_noop(aws: Any) -> None:
    table, _ = aws
    store = _store(table)
    store.register_pending(
        system_id="cosmos",
        external_ref="act-1",
        caller="c",
        mode="http",
        operation="op",
    )
    first, _ = store.complete(
        system_id="cosmos", external_ref="act-1", result={"data": 1}
    )
    second, _row = store.complete(
        system_id="cosmos", external_ref="act-1", result={"data": 2}
    )
    assert first == CompletionOutcome.COMPLETED
    assert second == CompletionOutcome.DUPLICATE
    stored = store.get(system_id="cosmos", external_ref="act-1")
    assert stored is not None
    assert stored["result"] == {"data": 1}  # the first completion stands


# --------------------------------------------------------------------------
# Correlation store — the late-registration adoption path (§4.3)
# --------------------------------------------------------------------------


def test_late_callback_then_registration_adopts_the_stored_completion(aws: Any) -> None:
    table, _ = aws
    store = _store(table)
    # A callback arrives BEFORE the correlation row exists (late ref).
    outcome, row = store.complete(
        system_id="cosmos", external_ref="act-late", result={"data": {"state": "done"}}
    )
    assert outcome == CompletionOutcome.STORED_FOR_AUDIT
    assert row is not None and row["state"] == "audit-only"
    assert "caller" not in row or row["caller"] is None  # audit rows carry no caller

    # The invoke's registration then hits the existing audit-only row.
    reg_outcome, existing = store.register_pending(
        system_id="cosmos",
        external_ref="act-late",
        caller="inventory-sync",
        mode="http",
        operation="applyInventoryUpdate",
    )
    assert reg_outcome == RegistrationOutcome.ADOPT_AUDIT
    assert existing is not None and existing["state"] == "audit-only"
    assert existing["result"] == {"data": {"state": "done"}}

    # The caller adopts: the row moves to completed with caller/mode + a
    # fresh confirmationId; the stored result stands.
    adopted = store.adopt_audit(
        system_id="cosmos",
        external_ref="act-late",
        caller="inventory-sync",
        mode="http",
    )
    assert adopted is True
    stored = store.get(system_id="cosmos", external_ref="act-late")
    assert stored is not None
    assert stored["state"] == "completed"
    assert stored["caller"] == "inventory-sync"
    assert stored["mode"] == "http"
    assert stored["confirmationId"]
    assert stored["result"] == {"data": {"state": "done"}}

    # A second registration now sees the completed row (duplicate).
    again, _ = store.register_pending(
        system_id="cosmos",
        external_ref="act-late",
        caller="inventory-sync",
        mode="http",
        operation="applyInventoryUpdate",
    )
    assert again == RegistrationOutcome.DUPLICATE


def test_adopt_audit_on_a_non_audit_row_fails(aws: Any) -> None:
    table, _ = aws
    store = _store(table)
    store.register_pending(
        system_id="cosmos",
        external_ref="act-1",
        caller="c",
        mode="http",
        operation="op",
    )
    adopted = store.adopt_audit(
        system_id="cosmos", external_ref="act-1", caller="c", mode="http"
    )
    assert adopted is False  # the conditional (state='audit-only') failed


# --------------------------------------------------------------------------
# Correlation store — delivery primitives (§4.4)
# --------------------------------------------------------------------------


def test_delivery_primitives_and_sweeper_scan(aws: Any) -> None:
    table, _ = aws
    clock = FixedClock()
    store = _store(table, clock)
    store.register_pending(
        system_id="cosmos",
        external_ref="act-1",
        caller="c",
        mode="http",
        operation="op",
    )
    store.complete(system_id="cosmos", external_ref="act-1", result={"data": 1})
    # A pending row and an audit-only row must never surface in the scan.
    store.register_pending(
        system_id="cosmos",
        external_ref="act-pending",
        caller="c",
        mode="http",
        operation="op",
    )
    store.complete(system_id="cosmos", external_ref="act-audit", result={"data": 2})

    # The completion is due (nextAttemptAt = completion time <= now).
    due = store.scan_undelivered(now=FIXED_NOW)
    assert [row["pk"] for row in due] == ["cosmos#act-1"]

    # A delivery failure moves the backoff cursor and keeps it undelivered.
    assert store.record_delivery_failure(
        system_id="cosmos",
        external_ref="act-1",
        attempts=1,
        next_attempt_at=FIXED_NOW + 60,
    )
    assert store.scan_undelivered(now=FIXED_NOW) == []  # nextAttemptAt is in the future
    due = store.scan_undelivered(now=FIXED_NOW + 60)
    assert [row["pk"] for row in due] == ["cosmos#act-1"]
    stored = store.get(system_id="cosmos", external_ref="act-1")
    assert stored is not None
    assert stored["deliveryAttempts"] == 1

    # A successful delivery marks it delivered — the sweeper skips it.
    assert store.mark_delivered(system_id="cosmos", external_ref="act-1")
    assert store.scan_undelivered(now=FIXED_NOW + 3600) == []

    # mark_delivered on a non-completed row fails the condition.
    assert store.mark_delivered(system_id="cosmos", external_ref="act-pending") is False


def test_confirmation_id_is_stable_across_redeliveries(aws: Any) -> None:
    """The sweeper re-sends the same body: confirmationId is generated at
    completion time and never changes (§4.4)."""
    table, _ = aws
    store = _store(table)
    store.register_pending(
        system_id="cosmos",
        external_ref="act-1",
        caller="c",
        mode="http",
        operation="op",
    )
    store.complete(system_id="cosmos", external_ref="act-1", result={"data": 1})
    first = store.get(system_id="cosmos", external_ref="act-1")
    store.record_delivery_failure(
        system_id="cosmos",
        external_ref="act-1",
        attempts=1,
        next_attempt_at=FIXED_NOW + 60,
    )
    second = store.get(system_id="cosmos", external_ref="act-1")
    assert first is not None and second is not None
    assert first["confirmationId"] == second["confirmationId"]


def test_reads_coerce_decimal_numbers_to_json_safe(aws: Any) -> None:
    """BB-DEV-5 (test-report §10.16): DynamoDB reads numbers back as
    **Decimal** (boto3's default deserializer). ``get`` and
    ``scan_undelivered`` coerce Decimal → int/float at the read boundary, so
    every echo path (poll step 2a, the delivery sweeper, the late-registration
    adoption) is JSON-safe at the source — pre-fix the rows carried Decimal
    and ``json.dumps`` raised ``TypeError`` (the hub ``/poll`` 500)."""
    table, _ = aws
    store = _store(table)
    store.register_pending(
        system_id="cosmos",
        external_ref="act-1",
        caller="inventory-sync",
        mode="http",
        operation="activateService",
    )
    store.complete(
        system_id="cosmos",
        external_ref="act-1",
        result={"data": {"amount": 19.99, "count": 3, "nested": [1.5]}},
    )

    # The hazard is real at the DynamoDB level: the raw item carries Decimal
    # numbers (the fixture table is a real moto DynamoDB table).
    raw = table.get_item(Key={"pk": "cosmos#act-1"})["Item"]
    assert isinstance(raw["result"]["data"]["count"], Decimal)
    assert isinstance(raw["result"]["data"]["amount"], Decimal)

    # get() coerces at the read boundary: integral → int, fractional → float.
    row = store.get(system_id="cosmos", external_ref="act-1")
    assert row is not None
    assert not _has_decimal(row)
    assert row["result"]["data"] == {"amount": 19.99, "count": 3, "nested": [1.5]}
    assert isinstance(row["result"]["data"]["count"], int)
    assert isinstance(row["result"]["data"]["amount"], float)
    assert isinstance(row["result"]["data"]["nested"][0], float)

    # scan_undelivered (the delivery sweeper's read) coerces too.
    due = store.scan_undelivered(now=FIXED_NOW)
    assert [r["pk"] for r in due] == ["cosmos#act-1"]
    assert not _has_decimal(due[0])


def _has_decimal(value: Any) -> bool:
    """True when any nested value is a Decimal."""
    if isinstance(value, Decimal):
        return True
    if isinstance(value, dict):
        return any(_has_decimal(item) for item in value.values())
    if isinstance(value, list):
        return any(_has_decimal(item) for item in value)
    return False


# --------------------------------------------------------------------------
# Rate-limit token bucket (§3.4)
# --------------------------------------------------------------------------


def test_bucket_initializes_at_burst_and_rejects_below_one(aws: Any) -> None:
    _, rate = aws
    clock = FixedClock()
    bucket = TokenBucket(table=rate, clock=clock)
    # burst 3: three acquires succeed, the fourth rejects (no time passed).
    assert bucket.try_acquire(system_id="s1", requests_per_second=1, burst=3)
    assert bucket.try_acquire(system_id="s1", requests_per_second=1, burst=3)
    assert bucket.try_acquire(system_id="s1", requests_per_second=1, burst=3)
    assert not bucket.try_acquire(system_id="s1", requests_per_second=1, burst=3)
    stored = rate.get_item(Key={"pk": "s1"})["Item"]
    assert float(stored["tokens"]) == pytest.approx(0.0)
    assert int(stored["version"]) == 3


def test_bucket_refills_from_last_refill(aws: Any) -> None:
    _, rate = aws
    clock = FixedClock()
    bucket = TokenBucket(table=rate, clock=clock)
    for _ in range(3):
        assert bucket.try_acquire(system_id="s1", requests_per_second=2, burst=3)
    assert not bucket.try_acquire(system_id="s1", requests_per_second=2, burst=3)
    # 1 second at 2 rps refills 2 tokens (capped at burst).
    clock.now += 1.0
    assert bucket.try_acquire(system_id="s1", requests_per_second=2, burst=3)
    assert bucket.try_acquire(system_id="s1", requests_per_second=2, burst=3)
    assert not bucket.try_acquire(system_id="s1", requests_per_second=2, burst=3)


def test_bucket_refill_is_capped_at_burst(aws: Any) -> None:
    _, rate = aws
    clock = FixedClock()
    bucket = TokenBucket(table=rate, clock=clock)
    assert bucket.try_acquire(system_id="s1", requests_per_second=10, burst=2)
    # A long idle period refills to at most burst (2), not beyond.
    clock.now += 10_000.0
    assert bucket.try_acquire(system_id="s1", requests_per_second=10, burst=2)
    assert bucket.try_acquire(system_id="s1", requests_per_second=10, burst=2)
    assert not bucket.try_acquire(system_id="s1", requests_per_second=10, burst=2)


def test_bucket_conflict_retries_once_then_succeeds(aws: Any) -> None:
    """The OCC conditional update: a version conflict retries steps 1–4 once
    and the retry succeeds (the re-read sees the new version)."""
    _, rate = aws
    clock = FixedClock()
    inner = TokenBucket(table=rate, clock=clock)
    # Prime the bucket so the row exists.
    assert inner.try_acquire(system_id="s1", requests_per_second=1, burst=5)

    conflicts = {"left": 1}

    class ConflictOnceTable:
        def __init__(self) -> None:
            self.update_calls = 0

        def get_item(self, **kwargs: Any) -> dict[str, Any]:
            result: dict[str, Any] = rate.get_item(**kwargs)
            return result

        def update_item(self, **kwargs: Any) -> dict[str, Any]:
            self.update_calls += 1
            if conflicts["left"] > 0:
                conflicts["left"] -= 1
                raise _conditional_error()
            result: dict[str, Any] = rate.update_item(**kwargs)
            return result

    wrapper = ConflictOnceTable()
    bucket = TokenBucket(table=wrapper, clock=clock)
    assert bucket.try_acquire(system_id="s1", requests_per_second=1, burst=5)
    assert wrapper.update_calls == 2  # one conflict + one successful retry


def test_bucket_second_conflict_rejects(aws: Any) -> None:
    """A second conflict rejects as rate-limited (retryable) — exactly two
    update attempts, then False."""
    _, rate = aws
    clock = FixedClock()
    inner = TokenBucket(table=rate, clock=clock)
    assert inner.try_acquire(system_id="s1", requests_per_second=1, burst=5)
    wrapper = AlwaysConflictTable(rate)
    bucket = TokenBucket(table=wrapper, clock=clock)
    assert not bucket.try_acquire(system_id="s1", requests_per_second=1, burst=5)
    assert wrapper.update_calls == 2  # one retry, then reject
