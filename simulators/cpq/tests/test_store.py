"""Unit tests for the run-state store (task 3.1, design §2a) against moto.

Counter atomicity, config update preserving the counter, newest-first paging
with consistent totals, TTL only on submissions, and reset clearing history.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from typing import Any

import boto3
import pytest

from cpq_simulator.store import (
    _DDB_MAX,
    SUBMISSION_TTL_SECONDS,
    CpqSimulatorStore,
    _ddb_decimal,
    _ddb_value,
)

TABLE = "cpq-simulator-state-test"


@pytest.fixture
def store(_moto_aws: Any) -> Any:
    dynamodb = boto3.resource("dynamodb", region_name="us-east-2")
    client = dynamodb.meta.client
    try:
        client.delete_table(TableName=TABLE)
    except client.exceptions.ResourceNotFoundException:
        pass
    dynamodb.create_table(
        TableName=TABLE,
        KeySchema=[
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
            {"AttributeName": "entity", "AttributeType": "S"},
            {"AttributeName": "created_at", "AttributeType": "N"},
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": "gsi1",
                "KeySchema": [
                    {"AttributeName": "entity", "KeyType": "HASH"},
                    {"AttributeName": "created_at", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            }
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    yield CpqSimulatorStore(TABLE)


def _submission(i: int, **overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "id": f"sub-{i:04d}",
        "externalId": f"ext-{i}",
        "idempotencyKey": f"key-{i}",
        "templateId": "tpl-ott-dia-3site",
        "scenario": "happy",
        "channel": "sync",
        "status": "completed",
        "attempts": 1,
        "createdAt": "2026-12-06T18:00:00Z",
    }
    record.update(overrides)
    return record


# -- counter atomicity ---------------------------------------------------------


def test_counter_increments_are_never_lost(store: CpqSimulatorStore) -> None:
    """Concurrent increments never lost (design §2a atomic counter)."""
    store.put_config({"scenario": "happy", "seed": "s"})
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(
            pool.map(lambda _: store.increment_submission_counter(), range(40))
        )
    assert sorted(results) == list(range(1, 41))
    config = store.get_config()
    assert config is not None
    assert config["submissionCounter"] == 40


def test_increment_on_missing_config_starts_at_one(store: CpqSimulatorStore) -> None:
    assert store.increment_submission_counter() == 1
    assert store.increment_submission_counter() == 2


# -- config updates preserve the counter ---------------------------------------


def test_config_update_preserves_the_counter(store: CpqSimulatorStore) -> None:
    store.put_config({"scenario": "happy", "seed": "s", "targetUrl": None})
    store.increment_submission_counter()
    store.increment_submission_counter()
    store.put_config({"scenario": "slow", "latencyMs": 2000})
    config = store.get_config()
    assert config is not None
    assert config["scenario"] == "slow"
    assert config["latencyMs"] == 2000
    # the counter survived the config write (never touched)
    assert config["submissionCounter"] == 2
    assert "updatedAt" in config


def test_config_update_never_writes_the_counter_key(store: CpqSimulatorStore) -> None:
    """The UpdateExpression sets only config fields — submissionCounter is not
    among them even if a caller passes it (T-7 closed payload)."""
    store.put_config({"scenario": "happy", "seed": "s"})
    store.increment_submission_counter()
    store.put_config({"submissionCounter": 999})  # ignored: not a mutable field
    config = store.get_config()
    assert config is not None
    assert config["submissionCounter"] == 1


def test_put_config_if_absent_get_or_create(store: CpqSimulatorStore) -> None:
    assert store.put_config_if_absent({"scenario": "happy", "seed": "s"}) is True
    assert store.put_config_if_absent({"scenario": "evil", "seed": "x"}) is False
    config = store.get_config()
    assert config is not None
    assert config["scenario"] == "happy"


# -- paging ---------------------------------------------------------------------


def test_filtered_listing_is_newest_first_too(store: CpqSimulatorStore) -> None:
    """RC-1: the filtered path (``_query_entity``) pages newest-first.

    DynamoDB's ``ScanIndexForward`` polarity is inverted (``True`` =
    ascending); wiring ``newest_first`` straight through made every filtered
    listing oldest-first. The filtered page must match the unfiltered order
    restricted to the matches.
    """
    for i in range(1, 7):
        status = "completed" if i % 2 else "failed"
        store.write_submission(_submission(i, status=status))
        time.sleep(0.01)
    unfiltered, total = store.list_submissions(offset=0, limit=50)
    assert total == 6
    filtered, ftotal = store.list_submissions(
        offset=0, limit=50, filters={"status": "completed"}
    )
    assert ftotal == 3
    expected = [item["id"] for item in unfiltered if item["status"] == "completed"]
    assert [item["id"] for item in filtered] == expected
    # newest-first: the first completed record is sub-0005 (the newest odd)
    assert filtered[0]["id"] == "sub-0005"
    # paging from the newest end
    page, _total = store.list_submissions(
        offset=1, limit=1, filters={"status": "failed"}
    )
    assert page[0]["id"] == "sub-0004"


def test_newest_first_paging_with_consistent_totals(store: CpqSimulatorStore) -> None:
    for i in range(1, 13):
        # stagger created_at so ordering is deterministic
        store.write_submission(_submission(i))
        time.sleep(0.01)
    page, total = store.list_submissions(offset=0, limit=5)
    assert total == 12
    assert len(page) == 5
    # newest first: sub-0012 … sub-0008
    assert [item["id"] for item in page] == [
        "sub-0012",
        "sub-0011",
        "sub-0010",
        "sub-0009",
        "sub-0008",
    ]
    page2, total2 = store.list_submissions(offset=5, limit=5)
    assert total2 == 12
    assert [item["id"] for item in page2] == [
        "sub-0007",
        "sub-0006",
        "sub-0005",
        "sub-0004",
        "sub-0003",
    ]
    page3, _ = store.list_submissions(offset=10, limit=5)
    assert [item["id"] for item in page3] == ["sub-0002", "sub-0001"]


def test_paging_with_filters_counts_the_filtered_total(
    store: CpqSimulatorStore,
) -> None:
    for i in range(1, 8):
        store.write_submission(
            _submission(i, status="completed" if i % 2 else "rejected")
        )
    page, total = store.list_submissions(
        offset=0, limit=10, filters={"status": "rejected"}
    )
    assert total == 3
    assert {item["id"] for item in page} == {"sub-0002", "sub-0004", "sub-0006"}


def test_latest_submission_is_the_newest(store: CpqSimulatorStore) -> None:
    store.write_submission(_submission(1))
    time.sleep(0.01)
    store.write_submission(_submission(2))
    latest = store.latest_submission()
    assert latest is not None
    assert latest["id"] == "sub-0002"


def test_latest_submission_none_when_empty(store: CpqSimulatorStore) -> None:
    assert store.latest_submission() is None


# -- TTL ------------------------------------------------------------------------


def test_ttl_attribute_present_only_on_submissions(store: CpqSimulatorStore) -> None:
    before = int(time.time())
    store.write_submission(_submission(1))
    store.put_config({"scenario": "happy", "seed": "s"})
    store.put_template_if_absent(
        {"pk": "TEMPLATE#t", "sk": "TEMPLATE", "id": "t", "name": "t"}
    )
    store.put_scenario_if_absent(
        {"pk": "SCENARIO#happy", "sk": "SCENARIO", "name": "happy"}
    )

    submission = store.get_submission("sub-0001")
    assert submission is not None
    ttl = int(submission["ttl"])
    assert (
        before + SUBMISSION_TTL_SECONDS - 5
        <= ttl
        <= before + SUBMISSION_TTL_SECONDS + 5
    )

    config = store.get_config()
    assert config is not None and "ttl" not in config
    template = store.get_template("t")
    assert template is not None and "ttl" not in template
    scenario = store.get_scenario("happy")
    assert scenario is not None and "ttl" not in scenario


# -- reset ----------------------------------------------------------------------


def test_reset_clears_history_and_restores_config(store: CpqSimulatorStore) -> None:
    for i in range(1, 6):
        store.write_submission(_submission(i))
    store.put_config({"scenario": "slow", "seed": "custom"})
    store.increment_submission_counter()

    cleared = store.delete_all_submissions()
    assert cleared == 5
    page, total = store.list_submissions(offset=0, limit=10)
    assert page == [] and total == 0

    store.restore_config({"scenario": "happy", "seed": "demo-seed-1"})
    config = store.get_config()
    assert config is not None
    assert config["scenario"] == "happy"
    assert config["seed"] == "demo-seed-1"
    assert config["submissionCounter"] == 0


# -- templates and scenarios (seeded state) -------------------------------------


def test_template_and_scenario_get_or_create(store: CpqSimulatorStore) -> None:
    item = {
        "pk": "TEMPLATE#tpl-1",
        "sk": "TEMPLATE",
        "id": "tpl-1",
        "name": "one",
        "created_at": 1_765_000_000_000,
    }
    assert store.put_template_if_absent(item) is True
    assert store.put_template_if_absent({**item, "name": "overwritten"}) is False
    assert store.get_template("tpl-1") is not None
    assert store.get_template("tpl-1")["name"] == "one"

    scenario = {
        "pk": "SCENARIO#happy",
        "sk": "SCENARIO",
        "name": "happy",
        "created_at": 1_765_000_000_000,
    }
    assert store.put_scenario_if_absent(scenario) is True
    assert store.put_scenario_if_absent({**scenario, "name": "other"}) is False
    assert len(store.list_scenarios()) == 1
    assert len(store.list_templates()) == 1


def test_update_submission_per_attempt(store: CpqSimulatorStore) -> None:
    store.write_submission(_submission(1, status="pending"))
    store.update_submission(
        "sub-0001",
        {
            "status": "completed",
            "responseStatus": 201,
            "orderId": "po-1",
            "attempts": 2,
            "attemptLog": [{"attempt": 1, "outcome": "failed"}],
            "updatedAt": "2026-12-06T18:00:01Z",
        },
    )
    record = store.get_submission("sub-0001")
    assert record is not None
    assert record["status"] == "completed"
    assert record["orderId"] == "po-1"
    assert record["attempts"] == 2
    assert record["attemptLog"] == [{"attempt": 1, "outcome": "failed"}]


def test_get_missing_submission_is_none(store: CpqSimulatorStore) -> None:
    assert store.get_submission("nope") is None


# -- DynamoDB number conversion (TEST-CPQ-2) -----------------------------------


def test_ddb_decimal_passes_through_representable_values() -> None:
    assert _ddb_decimal(0.0) == Decimal(0)
    assert _ddb_decimal(0.25) == Decimal("0.25")
    assert _ddb_decimal(1.5) == Decimal("1.5")
    assert _ddb_decimal(100.0) == Decimal(100)


def test_ddb_decimal_clamps_denormalized_values() -> None:
    """TEST-CPQ-2: a denormalized double clamps to zero, never Underflow.

    ``2.2250738585072014e-308`` (the smallest positive denormalized double)
    is a schema-valid ``failureRate``; boto3's ``DYNAMODB_CONTEXT`` traps
    ``Underflow`` for it, so the store clamps to zero instead.
    """
    assert _ddb_decimal(2.2250738585072014e-308) == Decimal(0)
    assert _ddb_decimal(5e-324) == Decimal(0)  # the smallest denormalized double


def test_ddb_decimal_clamps_overflow_values() -> None:
    assert _ddb_decimal(1e308) == _DDB_MAX
    assert _ddb_decimal(1.7976931348623157e308) == _DDB_MAX  # float max


def test_ddb_value_recurses_and_clamps_nested_floats() -> None:
    nested = {"failureRate": 2.2250738585072014e-308, "keep": 0.5}
    assert _ddb_value(nested) == {"failureRate": Decimal(0), "keep": Decimal("0.5")}
