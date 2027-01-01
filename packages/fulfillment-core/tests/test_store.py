"""Task 2.1 — item builders, GSI queries and TTL placement (design §2)."""

from __future__ import annotations

from typing import Any

import pytest

from fulfillment_core.plan import compute_plan
from fulfillment_core.profile import VendorProfile, WorkTypeDef
from fulfillment_core.rng import work_id
from fulfillment_core.store import (
    RUN_ITEM_TTL_SECONDS,
    config_key,
    failseen_key,
    idem_key,
    padded_ms,
    record_key,
    scenario_key,
    work_index_key,
    work_key,
    worktype_key,
)

DEFINITION = WorkTypeDef(
    name="ott-security-activation",
    kind="activate",
    service_category="ott-security",
    status_progression=("pending", "received", "in-progress", "completed"),
    step_durations_ms=(0, 2000, 5000, 9000),
    description="test",
)

PROFILE = VendorProfile(
    system_id="cosmos",
    resource_name="workOrder",
    collection_key="workOrders",
    cancel_collection_key="workOrderCancellations",
    id_prefix="wo-",
    status_vocabulary=(
        "pending",
        "received",
        "scheduled",
        "in-progress",
        "completed",
        "failed",
        "cancelled",
    ),
    failure_error_code="FULFILLMENT_FAILED",
    work_types=(DEFINITION,),
)


def test_key_builders() -> None:
    assert config_key() == {"pk": "CONFIG", "sk": "global"}
    assert worktype_key("x") == {"pk": "WORKTYPE", "sk": "x"}
    assert scenario_key("happy-path") == {"pk": "SCENARIO", "sk": "happy-path"}
    assert work_key("wo-abc") == {"pk": "WORK#wo-abc", "sk": "WORK"}
    assert work_index_key("oi-1", "wo-abc") == {"pk": "WORKIDX#oi-1", "sk": "wo-abc"}
    assert record_key("wo-abc") == {"pk": "RECORD#wo-abc", "sk": "RECORD"}
    assert idem_key("k1") == {"pk": "IDEM#k1", "sk": "IDEM"}
    assert failseen_key("k1") == {"pk": "FAILSEEN#k1", "sk": "SEEN"}


def test_padded_ms_is_lexicographically_numeric() -> None:
    assert padded_ms(1) < padded_ms(1_000_000_000_000)
    assert padded_ms(5) == "0000000000005"
    assert len(padded_ms(1_700_000_000_000)) == 13


def test_work_item_round_trip_and_ttl(store: object) -> None:

    s: Any = store
    wid = work_id(
        "wo-", "demo-seed-1", "oi-1", "site-a", "ott-security-activation", "k1"
    )
    plan = compute_plan(
        PROFILE,
        DEFINITION,
        scenario="happy-path",
        seed="demo-seed-1",
        site_ref="site-a",
        work_id=wid,
        accepted_at_ms=1_700_000_000_000,
        callback_delay_ms=500,
        partial_failure_threshold=0.5,
        fail_after_offset_ms=2000,
    )
    now = 1_700_000_000_000
    s.transact_accept(
        work_item={
            **work_key(wid),
            "workId": wid,
            "workType": "ott-security-activation",
            "orderItemRef": "oi-1",
            "siteRef": "site-a",
            "acceptedAt": now,
            "outcomePlan": plan.to_item(),
            "callbackState": "scheduled",
            "callbackAttempts": 0,
            "updatedAt": now,
            "GSI2PK": "CALLBACKS",
            "GSI2SK": padded_ms(plan.callback_due_at_ms),
            "ttl": now // 1000 + RUN_ITEM_TTL_SECONDS,
        },
        record_item={
            **record_key(wid),
            "recordId": wid,
            "kind": "activate",
            "workRef": wid,
            "workType": "ott-security-activation",
            "orderItemRef": "oi-1",
            "siteRef": "site-a",
            "scenario": "happy-path",
            "status": "pending",
            "idempotencyKey": "k1",
            "createdAt": now,
            "updatedAt": now,
            "GSI1PK": "RECORDS",
            "GSI1SK": f"{padded_ms(now)}#{wid}",
            "ttl": now // 1000 + RUN_ITEM_TTL_SECONDS,
        },
        index_item={
            **work_index_key("oi-1", wid),
            "workId": wid,
            "workType": "ott-security-activation",
            "acceptedAt": now,
            "ttl": now // 1000 + RUN_ITEM_TTL_SECONDS,
        },
        idem_item={
            **idem_key("k1"),
            "operation": "accept",
            "workId": wid,
            "responseStatus": 201,
            "responseBody": {"workOrderId": wid},
            "createdAt": now,
            "ttl": now // 1000 + RUN_ITEM_TTL_SECONDS,
        },
    )
    work = s.get_work(wid)
    assert work is not None
    assert work["callbackState"] == "scheduled"
    # TTL on run items only: acceptedAt + 30 d.
    assert work["ttl"] == now // 1000 + RUN_ITEM_TTL_SECONDS
    record = s.get_record(wid)
    assert record is not None and record["ttl"] == now // 1000 + RUN_ITEM_TTL_SECONDS
    # Config / work types / scenarios never expire.
    config = s.get_config()
    assert config is not None and "ttl" not in config


def test_gsi1_time_ordered_pagination_newest_first(store: object) -> None:

    s: Any = store
    base = 1_700_000_000_000
    for i in range(5):
        now = base + i * 1000
        wid = f"wo-{i:03d}"
        s.put_record(
            {
                **record_key(wid),
                "recordId": wid,
                "kind": "activate",
                "workRef": wid,
                "orderItemRef": "oi-1",
                "siteRef": "site-a",
                "scenario": "happy-path",
                "status": "pending",
                "idempotencyKey": f"k{i}",
                "createdAt": now,
                "updatedAt": now,
                "GSI1PK": "RECORDS",
                "GSI1SK": f"{padded_ms(now)}#{wid}",
                "ttl": now // 1000 + RUN_ITEM_TTL_SECONDS,
            }
        )
    items = s.query_records()
    assert [item["recordId"] for item in items] == [
        "wo-004",
        "wo-003",
        "wo-002",
        "wo-001",
        "wo-000",
    ]
    # Filters are FilterExpressions on the query.
    filtered = s.query_records(filters={"siteRef": "site-a"})
    assert len(filtered) == 5
    assert s.query_records(filters={"siteRef": "site-z"}) == []


def test_gsi2_due_and_undelivered_query(store: object) -> None:

    s: Any = store
    base = 1_700_000_000_000
    # Two scheduled works (due at base+1000, base+2000) and one delivered.
    for i, (wid, due, state) in enumerate(
        [
            ("wo-d1", base + 1000, "scheduled"),
            ("wo-d2", base + 2000, "scheduled"),
            ("wo-x", base + 3000, "delivered"),
        ]
    ):
        item: dict[str, Any] = {
            **work_key(wid),
            "workId": wid,
            "workType": "ott-security-activation",
            "orderItemRef": "oi-1",
            "siteRef": "site-a",
            "acceptedAt": base,
            "callbackState": state,
            "callbackAttempts": 0,
            "updatedAt": base,
            "ttl": base // 1000 + RUN_ITEM_TTL_SECONDS,
        }
        if state == "scheduled":
            item["GSI2PK"] = "CALLBACKS"
            item["GSI2SK"] = padded_ms(due)
        s._put(item)
    due_now = s.query_callbacks_due(base + 1500)
    assert [item["workId"] for item in due_now] == ["wo-d1"]  # only the earlier due
    due_later = s.query_callbacks_due(base + 2500)
    assert [item["workId"] for item in due_later] == ["wo-d1", "wo-d2"]
    # The delivery mark removes the GSI2 keys — the work leaves the scan.
    assert s.mark_callback_state("wo-d1", "delivered", now_ms=base + 1500) is True
    assert [item["workId"] for item in s.query_callbacks_due(base + 2500)] == ["wo-d2"]


def test_deterministic_record_ids(store: object) -> None:
    from fulfillment_core.rng import rejection_record_id

    wid = work_id(
        "wo-", "demo-seed-1", "oi-1", "site-a", "ott-security-activation", "k1"
    )
    assert wid == work_id(
        "wo-", "demo-seed-1", "oi-1", "site-a", "ott-security-activation", "k1"
    )
    rej = rejection_record_id("demo-seed-1", "happy-path", "k1", 2)
    assert rej.startswith("rej-") and len(rej) == 16


def test_update_config_separates_set_and_remove_clauses(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Setting one field while clearing another sends a valid expression.

    Regression: the clauses were joined with a comma. DynamoDB refuses that
    (``Syntax error; token: "REMOVE"``) but moto accepts it, so the expression
    text itself is checked.
    """
    sent: list[str] = []
    real = store._table.update_item

    def spy(**kwargs: Any) -> Any:
        sent.append(kwargs["UpdateExpression"])
        return real(**kwargs)

    monkeypatch.setattr(store._table, "update_item", spy)
    store.update_config({"scenario": "partial-failure", "callbackUrl": None})

    assert sent == ["SET #scenario = :scenario REMOVE #callbackUrl"]
    config = store.get_config()
    assert config["scenario"] == "partial-failure"
    assert "callbackUrl" not in config
