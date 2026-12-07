"""Unit tests for the ``hub`` handler (task 3.3).

Covers the task verify clauses: 201 + ``Location`` + subscription resource;
duplicate ``Idempotency-Key`` returns the original result with no second
registration; invalid query/callback → 400 with non-empty ``code``/``reason``
and no row inserted; a second active registration for a consumer → 409
``AlreadyRegistered``; TMF630 identity fields and paging on list.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from botocore.exceptions import ClientError
from conftest import FakeDSQL, FakeEventBridge, FakePolicyClient, FakeSqs
from event_hub_principals import OPERATOR
from galaxy_common.auth import use_caller
from galaxy_common.handler import TmfRequest, parse_request
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from event_hub import deps, subscriptions
from event_hub.subscriptions import (
    list_hub,
    register_listener,
    retrieve_hub,
    unregister_listener,
)

BASE = "/tmf-api/event/v4"


def _request(
    method: str,
    path: str,
    *,
    body: Any = None,
    headers: dict[str, str] | None = None,
    query_string: str = "",
) -> TmfRequest:
    return parse_request(
        make_api_event(
            method=method,
            path=path,
            body=body,
            headers=headers or {},
            query_string=query_string,
        )
    )


def _register_request(
    *,
    callback: str = "sqs:demo-consumer",
    query: str = "eventType=ProductOrderStateChangeEvent&orderid=po-1",
    key: str = "key-1",
) -> TmfRequest:
    return _request(
        "POST",
        f"{BASE}/hub",
        body={"callback": callback, "query": query},
        headers={"Idempotency-Key": key},
    )


def _seed_active(dsql: FakeDSQL, *, consumer_id: str = "demo-consumer") -> uuid.UUID:
    sub_id = uuid.uuid4()
    dsql.seed(
        "event_subscription",
        [
            {
                "id": sub_id,
                "callback": f"sqs:{consumer_id}",
                "consumer_id": consumer_id,
                "query": "",
                "query_json": {},
                "state": "active",
                "queue_name": f"galaxy-eventhub-{consumer_id}",
                "dlq_name": f"galaxy-eventhub-{consumer_id}-dlq",
                "rule_name": f"galaxy-eventhub-rule-{sub_id}",
                "queue_hub_owned": True,
                "created_by": "operator-sub",
                "created_at": "2026-12-04T10:00:00+00:00",
                "retired_at": None,
            }
        ],
    )
    return sub_id


# --------------------------------------------------------------------------
# registerListener
# --------------------------------------------------------------------------


def test_register_201_with_location_and_resource(
    dsql: FakeDSQL, sqs: FakeSqs, events: FakeEventBridge, vp: FakePolicyClient
) -> None:
    with use_caller(OPERATOR):
        resp = register_listener(_register_request())
    assert resp.status == 201
    body = resp.body
    assert body["@type"] == "Hub"
    assert body["id"] and body["href"]
    assert body["callback"] == "sqs:demo-consumer"
    assert body["consumerId"] == "demo-consumer"
    assert body["state"] == "active"
    assert body["query"] == "eventType=ProductOrderStateChangeEvent&orderid=po-1"
    assert resp.headers["Location"] == body["href"]
    assert body["href"].startswith(f"{BASE}/hub/")
    # The row is stored with the parsed query and the caller subject.
    rows = dsql.sql_for("INSERT INTO event_subscription")
    assert len(rows) == 1
    params = rows[0][1]
    assert params is not None
    assert params[2] == "demo-consumer"
    assert json.loads(str(params[4])) == {
        "eventType": "ProductOrderStateChangeEvent",
        "orderid": "po-1",
    }
    # Provisioning ran: queue (4-day) + DLQ (14-day) + redrive policy + rule.
    assert "galaxy-eventhub-demo-consumer" in sqs.queues
    assert "galaxy-eventhub-demo-consumer-dlq" in sqs.queues
    assert (
        sqs.queues["galaxy-eventhub-demo-consumer"]["attributes"][
            "MessageRetentionPeriod"
        ]
        == "345600"
    )
    assert (
        sqs.queues["galaxy-eventhub-demo-consumer-dlq"]["attributes"][
            "MessageRetentionPeriod"
        ]
        == "1209600"
    )
    policy = json.loads(
        sqs.queues["galaxy-eventhub-demo-consumer"]["attributes"]["RedrivePolicy"]
    )
    assert policy["maxReceiveCount"] == "5"
    rule_names = list(events.rules)
    assert len(rule_names) == 1
    pattern = json.loads(events.rules[rule_names[0]]["EventPattern"])
    assert pattern == {
        "detail-type": [{"suffix": ".ProductOrderStateChangeEvent"}],
        "detail": {"orderid": ["po-1"]},
    }


def test_register_empty_query_matches_all(
    dsql: FakeDSQL, sqs: FakeSqs, events: FakeEventBridge
) -> None:
    with use_caller(OPERATOR):
        register_listener(_register_request(query=""))
    rule = next(iter(events.rules.values()))
    assert json.loads(rule["EventPattern"]) == {"source": [{"prefix": "urn:galaxy:"}]}


def test_invalid_callback_is_rejected_without_a_row(
    dsql: FakeDSQL, sqs: FakeSqs, events: FakeEventBridge
) -> None:
    with use_caller(OPERATOR), pytest.raises(TmfApiError) as excinfo:
        register_listener(_register_request(callback="https://example.com/hook"))
    error = excinfo.value
    assert error.kind is TmfErrorKind.VALIDATION
    assert error.code == "400"
    assert error.reason == "InvalidCallback"
    assert error.message  # non-empty reason/message per the contract
    assert dsql.sql_for("INSERT INTO event_subscription") == []
    # Only the shared probe queue exists (the fixture seeds it); no consumer
    # queue and no rule were provisioned.
    assert list(sqs.queues) == ["galaxy-eventhub-_probe"]
    assert events.rules == {}


def test_invalid_query_key_is_rejected_without_a_row(
    dsql: FakeDSQL, sqs: FakeSqs, events: FakeEventBridge
) -> None:
    with use_caller(OPERATOR), pytest.raises(TmfApiError) as excinfo:
        register_listener(_register_request(query="eventCategory=security"))
    error = excinfo.value
    assert error.kind is TmfErrorKind.VALIDATION
    assert error.code == "400"
    assert error.reason == "InvalidQuery"
    assert "eventCategory" in (error.message or "")
    assert dsql.sql_for("INSERT INTO event_subscription") == []


def test_query_value_over_bound_is_rejected(dsql: FakeDSQL) -> None:
    with use_caller(OPERATOR), pytest.raises(TmfApiError) as excinfo:
        register_listener(_register_request(query=f"subject={'s' * 257}"))
    assert excinfo.value.reason == "InvalidQuery"
    assert dsql.sql_for("INSERT INTO event_subscription") == []


def test_whole_query_over_bound_is_rejected(dsql: FakeDSQL) -> None:
    query = "&".join(f"subject={'s' * 200}#i" for i in range(11))
    assert len(query) > 2048
    with use_caller(OPERATOR), pytest.raises(TmfApiError) as excinfo:
        register_listener(_register_request(query=query))
    assert excinfo.value.reason == "InvalidQuery"


def test_second_active_registration_is_409(
    dsql: FakeDSQL, sqs: FakeSqs, events: FakeEventBridge
) -> None:
    _seed_active(dsql)
    with use_caller(OPERATOR), pytest.raises(TmfApiError) as excinfo:
        register_listener(_register_request())
    error = excinfo.value
    assert error.kind is TmfErrorKind.STATE_CONFLICT
    assert error.code == "409"
    assert error.reason == "AlreadyRegistered"
    assert "demo-consumer" in (error.message or "")
    # No second row, no provisioning.
    assert len(dsql.sql_for("INSERT INTO event_subscription")) == 0
    assert events.rules == {}


def test_missing_idempotency_key_is_rejected(dsql: FakeDSQL) -> None:
    request = _register_request()
    # Strip the key: the command requires it (§8.2 / contract).
    request = parse_request(
        make_api_event(
            method="POST", path=f"{BASE}/hub", body={"callback": "sqs:demo-consumer"}
        )
    )
    with use_caller(OPERATOR), pytest.raises(TmfApiError) as excinfo:
        subscriptions.hub_business(request)
    assert excinfo.value.reason == "MissingIdempotencyKey"
    assert excinfo.value.code == "400"


def test_registration_compensates_on_provisioning_failure(
    dsql: FakeDSQL, sqs: FakeSqs, events: FakeEventBridge
) -> None:
    # The rule creation fails hard → the row is retired (audit trail) and the
    # exception re-raises (the idempotency key is not consumed by the gateway).
    events.create_rule = _failing_create_rule  # type: ignore[method-assign]
    with use_caller(OPERATOR), pytest.raises(ClientError):
        register_listener(_register_request())
    rows = dsql.tables.get("event_subscription", [])
    assert len(rows) == 1
    assert rows[0]["state"] == "retired"


def _failing_create_rule(**kwargs: Any) -> dict[str, Any]:
    raise ClientError(
        {"Error": {"Code": "InternalError", "Message": "boom"}}, "CreateRule"
    )


# --------------------------------------------------------------------------
# rc-3: the one-active-per-consumer guard (DB-level, race-safe)
# --------------------------------------------------------------------------


def test_register_inserts_the_active_consumer_guard(
    dsql: FakeDSQL, sqs: FakeSqs, events: FakeEventBridge
) -> None:
    # The INSERT carries active_consumer_guard = consumer_id (the unique
    # index on it is the race-safe one-active-per-consumer enforcement).
    with use_caller(OPERATOR):
        register_listener(_register_request())
    inserts = dsql.sql_for("INSERT INTO event_subscription")
    assert len(inserts) == 1
    params = inserts[0][1]
    assert params is not None
    assert params[6] == "demo-consumer"  # active_consumer_guard


def test_concurrent_registration_race_maps_to_409(
    sqs: FakeSqs, events: FakeEventBridge
) -> None:
    """rc-3 race backstop: two concurrent same-consumer registrations insert
    different UUID PKs (no OCC conflict); the loser violates the unique index
    → UniqueViolation → 409 AlreadyRegistered."""
    import psycopg.errors
    from event_hub_fakedb import FakeDSQLProvider

    class RaceDSQL(FakeDSQL):
        def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> Any:
            if sql.startswith("INSERT INTO event_subscription"):
                raise psycopg.errors.UniqueViolation(
                    "duplicate key value violates unique constraint "
                    '"uk_event_subscription_active_consumer"'
                )
            return super().execute(sql, params)

    deps.set_provider(FakeDSQLProvider(RaceDSQL()))
    with use_caller(OPERATOR), pytest.raises(TmfApiError) as excinfo:
        register_listener(_register_request())
    error = excinfo.value
    assert error.kind is TmfErrorKind.STATE_CONFLICT
    assert error.code == "409"
    assert error.reason == "AlreadyRegistered"


# --------------------------------------------------------------------------
# rc-2: persist-failure compensation + stranded-row recovery
# --------------------------------------------------------------------------


class FailOncePersist(FakeDSQL):
    """Raises once on the provision-record persist (the rc-2 window)."""

    def __init__(self) -> None:
        super().__init__()
        self.fail = True

    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> Any:
        if self.fail and "SET queue_name = %s" in sql:
            self.fail = False
            raise RuntimeError("DSQL hiccup on persist")
        return super().execute(sql, params)


def test_persist_failure_compensates_and_retry_succeeds(
    sqs: FakeSqs, events: FakeEventBridge, vp: FakePolicyClient
) -> None:
    """rc-2: a persist failure after provisioning must NOT strand an active
    row — the rule is DELETED (ADR-0011), the hub-owned queues deleted, the
    row retired, and a retry with the same key succeeds (the deterministic
    rule name is free → CreateRule recreates it fresh)."""
    from event_hub_fakedb import FakeDSQLProvider

    conn = FailOncePersist()
    deps.set_provider(FakeDSQLProvider(conn))

    with use_caller(OPERATOR), pytest.raises(RuntimeError):
        register_listener(_register_request())

    # Compensation ran: the rule is DELETED and the queues deleted.
    assert events.deleted_rules == ["galaxy-eventhub-demo-consumer"]
    assert sqs.deleted == [
        "galaxy-eventhub-demo-consumer",
        "galaxy-eventhub-demo-consumer-dlq",
    ]
    # The row is retired (no stranded active row).
    rows = conn.tables.get("event_subscription", [])
    assert len(rows) == 1
    assert rows[0]["state"] == "retired"

    # A retry succeeds: the guard is free, the queues are recreated, and the
    # (deterministically named) existing rule converges via describe-and-verify.
    healthy = FakeDSQL()
    deps.set_provider(FakeDSQLProvider(healthy))
    with use_caller(OPERATOR):
        resp = register_listener(_register_request(key="key-retry"))
    assert resp.status == 201
    assert resp.body["state"] == "active"


def test_unregister_stranded_row_rederives_the_rule_name(
    dsql: FakeDSQL, sqs: FakeSqs, events: FakeEventBridge
) -> None:
    """rc-2: a stranded row (persist failed, rule_name NULL) is recoverable —
    unregister re-derives the deterministic rule name from consumer_id and
    DELETES the existing rule (delivery stops; ADR-0011)."""
    events.create_rule(
        name="galaxy-eventhub-demo-consumer",
        event_bus_name="galaxy-events",
        event_pattern="{}",
        targets=[{"Id": "delivery", "Arn": "arn:aws:sqs:us-east-2:123456789012:q"}],
    )
    sub_id = uuid.uuid4()
    dsql.seed(
        "event_subscription",
        [
            {
                "id": sub_id,
                "callback": "sqs:demo-consumer",
                "consumer_id": "demo-consumer",
                "query": "",
                "query_json": {},
                "state": "active",
                "queue_name": None,
                "dlq_name": None,
                "rule_name": None,  # stranded: the persist never ran
                "queue_hub_owned": None,
                "created_by": "operator-sub",
                "created_at": "2026-12-04T10:00:00+00:00",
                "retired_at": None,
            }
        ],
    )
    with use_caller(OPERATOR):
        resp = unregister_listener(_request("DELETE", f"{BASE}/hub/{sub_id}"))
    assert resp.status == 204
    # The deterministic rule name was re-derived and the rule DELETED.
    assert events.deleted_rules == ["galaxy-eventhub-demo-consumer"]
    assert dsql.tables["event_subscription"][0]["state"] == "retired"


# --------------------------------------------------------------------------
# listHub / retrieveHub — TMF630 identity fields + paging
# --------------------------------------------------------------------------


def test_list_hub_paging_headers_and_fields(
    dsql: FakeDSQL, vp: FakePolicyClient
) -> None:
    _seed_active(dsql)
    _seed_active(dsql, consumer_id="other-consumer")
    request = _request(
        "GET", f"{BASE}/hub", query_string="offset=0&limit=1&fields=state"
    )
    with use_caller(OPERATOR):
        resp = list_hub(request)
    assert resp.status == 200
    assert resp.headers["X-Total-Count"] == "2"
    assert resp.headers["X-Result-Count"] == "1"
    # fields= selection keeps the identity fields + the required properties.
    item = resp.body[0]
    assert set(item) == {
        "id",
        "href",
        "@type",
        "state",
        "callback",
        "consumerId",
        "createdAt",
    }


def test_list_hub_state_filter(dsql: FakeDSQL) -> None:
    sub_id = _seed_active(dsql)
    dsql.seed(
        "event_subscription",
        [
            {
                "id": uuid.uuid4(),
                "callback": "sqs:old-consumer",
                "consumer_id": "old-consumer",
                "query": "",
                "query_json": {},
                "state": "retired",
                "queue_name": None,
                "dlq_name": None,
                "rule_name": None,
                "queue_hub_owned": False,
                "created_by": "operator-sub",
                "created_at": "2026-12-03T10:00:00+00:00",
                "retired_at": "2026-12-04T09:00:00+00:00",
            }
        ],
    )
    with use_caller(OPERATOR):
        resp = list_hub(_request("GET", f"{BASE}/hub", query_string="state=retired"))
    assert resp.headers["X-Total-Count"] == "1"
    assert resp.body[0]["state"] == "retired"
    assert resp.body[0]["id"] != str(sub_id)


def test_retrieve_hub_200_and_404(dsql: FakeDSQL) -> None:
    sub_id = _seed_active(dsql)
    with use_caller(OPERATOR):
        resp = retrieve_hub(_request("GET", f"{BASE}/hub/{sub_id}"))
    assert resp.status == 200
    assert resp.body["id"] == str(sub_id)

    with use_caller(OPERATOR), pytest.raises(TmfApiError) as excinfo:
        retrieve_hub(_request("GET", f"{BASE}/hub/{uuid.uuid4()}"))
    assert excinfo.value.kind is TmfErrorKind.NOT_FOUND
    assert excinfo.value.code == "404"
    assert excinfo.value.reason == "NotFound"


# --------------------------------------------------------------------------
# unregisterListener — ordering, ownership-gated deletion, retry convergence
# --------------------------------------------------------------------------


def test_unregister_deletes_rule_before_retiring_and_deletes_queues(
    dsql: FakeDSQL, sqs: FakeSqs, events: FakeEventBridge
) -> None:
    timeline: list[str] = []
    events._timeline = timeline  # type: ignore[attr-defined]
    sqs._timeline = timeline  # type: ignore[attr-defined]
    # Record the retire UPDATE on the same timeline (cross-client ordering).
    original_execute = dsql.execute

    def recording_execute(sql: str, params: Any = None) -> Any:
        if "state = 'retired'" in sql:
            timeline.append("retire")
        return original_execute(sql, params)

    dsql.execute = recording_execute  # type: ignore[method-assign]
    sub_id = _seed_active(dsql)
    # The real rule exists on the bus and carries its delivery target
    # (m-0346: DeleteRule is rejected while any target remains).
    events.create_rule(
        name=f"galaxy-eventhub-rule-{sub_id}",
        event_bus_name="galaxy-events",
        event_pattern="{}",
        targets=[
            {
                "Id": "delivery",
                "Arn": "arn:aws:sqs:us-east-2:123456789012:galaxy-eventhub-demo-consumer",
            }
        ],
    )
    sqs.seed_queue("galaxy-eventhub-demo-consumer")
    sqs.seed_queue("galaxy-eventhub-demo-consumer-dlq")

    with use_caller(OPERATOR):
        resp = unregister_listener(_request("DELETE", f"{BASE}/hub/{sub_id}"))
    assert resp.status == 204
    # Ordering (m-0346): the rule's targets are REMOVED BEFORE DeleteRule.
    assert timeline.index(
        "remove_targets:galaxy-eventhub-rule-" + str(sub_id)
    ) < timeline.index("delete_rule:galaxy-eventhub-rule-" + str(sub_id))
    # Ordering: the rule is DELETED BEFORE the row is retired (the
    # spec-critical step; every failure mode converges on retry).
    assert timeline.index(
        "delete_rule:galaxy-eventhub-rule-" + str(sub_id)
    ) < timeline.index("retire")
    # test-eh-3: the delete targeted the CUSTOM bus (not the default bus,
    # which would raise ResourceNotFoundException and strand the unregister).
    delete_call = next(c for c in events.rule_calls if c["op"] == "delete_rule")
    assert delete_call["event_bus_name"] == "galaxy-events"
    # The row is retired.
    assert dsql.tables["event_subscription"][0]["state"] == "retired"
    # Hub-owned queues are deleted (delivery queue, then DLQ).
    assert sqs.deleted == [
        "galaxy-eventhub-demo-consumer",
        "galaxy-eventhub-demo-consumer-dlq",
    ]


def test_unregister_leaves_preprovisioned_queues(
    dsql: FakeDSQL, sqs: FakeSqs, events: FakeEventBridge
) -> None:
    # queue_hub_owned = false → the queues belong to the consumer's stack;
    # the hub never deletes them (T-17).
    sub_id = _seed_active(dsql)
    dsql.tables["event_subscription"][0]["queue_hub_owned"] = False
    sqs.seed_queue("galaxy-eventhub-demo-consumer")
    sqs.seed_queue("galaxy-eventhub-demo-consumer-dlq")

    with use_caller(OPERATOR):
        resp = unregister_listener(_request("DELETE", f"{BASE}/hub/{sub_id}"))
    assert resp.status == 204
    assert sqs.deleted == []
    assert "galaxy-eventhub-demo-consumer" in sqs.queues


def test_unregister_queue_delete_failure_still_204(
    dsql: FakeDSQL, sqs: FakeSqs, events: FakeEventBridge
) -> None:
    # Best-effort deletion: a failure is logged + metriced (OrphanQueue) and
    # never blocks the 204 (the row is already retired).
    sub_id = _seed_active(dsql)
    sqs.delete_error = ClientError(
        {"Error": {"Code": "InternalError", "Message": "boom"}}, "DeleteQueue"
    )
    with use_caller(OPERATOR):
        resp = unregister_listener(_request("DELETE", f"{BASE}/hub/{sub_id}"))
    assert resp.status == 204
    assert dsql.tables["event_subscription"][0]["state"] == "retired"


def test_unregister_unknown_or_retired_is_404(dsql: FakeDSQL) -> None:
    with use_caller(OPERATOR), pytest.raises(TmfApiError) as excinfo:
        unregister_listener(_request("DELETE", f"{BASE}/hub/{uuid.uuid4()}"))
    assert excinfo.value.kind is TmfErrorKind.NOT_FOUND

    sub_id = _seed_active(dsql)
    dsql.tables["event_subscription"][0]["state"] = "retired"
    with use_caller(OPERATOR), pytest.raises(TmfApiError) as excinfo:
        unregister_listener(_request("DELETE", f"{BASE}/hub/{sub_id}"))
    assert excinfo.value.kind is TmfErrorKind.NOT_FOUND


# --------------------------------------------------------------------------
# Handler level: idempotency (duplicate key → original result, no second row)
# --------------------------------------------------------------------------


class FakeLambdaContext:
    function_name = "event-hub-test"

    def get_remaining_time_in_millis(self) -> int:
        return 300000


def test_duplicate_idempotency_key_returns_original_result(
    dsql: FakeDSQL,
    sqs: FakeSqs,
    events: FakeEventBridge,
    vp: FakePolicyClient,
    as_caller: Any,
    moto_table: str,
) -> None:
    as_caller(OPERATOR)
    from event_hub.subscriptions import handler

    event = make_api_event(
        method="POST",
        path=f"{BASE}/hub",
        body={"callback": "sqs:demo-consumer", "query": ""},
        headers={"Idempotency-Key": "key-dup"},
    )
    first = handler(event, FakeLambdaContext())
    assert first["statusCode"] == 201
    second = handler(event, FakeLambdaContext())
    assert second["statusCode"] == 201
    # The original subscription id is replayed; no second registration.
    assert json.loads(first["body"])["id"] == json.loads(second["body"])["id"]
    assert len(dsql.sql_for("INSERT INTO event_subscription")) == 1
    assert len(events.rules) == 1


# --------------------------------------------------------------------------
# Activation verification wiring (tasks 3.3/3.5 — design › D1)
# --------------------------------------------------------------------------


def test_register_swaps_targets_to_the_consumer_queue(
    dsql: FakeDSQL, sqs: FakeSqs, events: FakeEventBridge
) -> None:
    """Happy path (201): the rule is provisioned targeting ONLY the probe
    queue, activation is verified (canary observed), the consumer target is
    attached and the probe detached — then the record is persisted."""
    with use_caller(OPERATOR):
        resp = register_listener(_register_request())
    assert resp.status == 201
    rule = next(iter(events.rules.values()))
    assert [t["Id"] for t in rule["Targets"]] == ["delivery"]
    assert rule["Targets"][0]["Arn"].endswith("galaxy-eventhub-demo-consumer")
    # The canary was published and consumed on the probe queue.
    assert len(events.put_events_calls) == 1
    assert sqs.messages.get("galaxy-eventhub-_probe") == []
    # The provisioning record is persisted on the row.
    updates = dsql.sql_for("SET queue_name = %s")
    assert len(updates) == 1


def test_register_activation_timeout_compensates_and_leaves_nothing(
    dsql: FakeDSQL,
    sqs: FakeSqs,
    events: FakeEventBridge,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bounded window expires (the rule never reports ENABLED) → a
    TMF-shaped 503 with non-empty code/reason; compensation DELETES the
    rule, deletes the hub-owned queues and retires the row."""
    from event_hub import provisioning

    class _Clock:
        def __init__(self) -> None:
            self.now = 1000.0

        def monotonic(self) -> float:
            return self.now

        def sleep(self, seconds: float) -> None:
            self.now += seconds

    clock = _Clock()
    monkeypatch.setattr(provisioning, "_monotonic", clock.monotonic)
    monkeypatch.setattr(provisioning, "_sleep", clock.sleep)
    # The budget is zero → the deadline is already at the fake clock's floor;
    # stage A polls until its own 5 s cap and expires.
    monkeypatch.setenv("GALAXY_EVENTHUB_ACTIVATION_BUDGET_S", "0")
    events.enabled_after_polls = 100  # never ENABLED within the budget

    with use_caller(OPERATOR), pytest.raises(TmfApiError) as excinfo:
        register_listener(_register_request())
    error = excinfo.value
    assert error.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert error.code == "503"  # non-empty code per the spec
    assert error.reason == "DeliveryActivationTimeout"
    # Compensation: the rule is DELETED (not disabled) — m-0346: its probe
    # target removed first — the hub-owned queues deleted, the row retired
    # (no active registration remains).
    assert events.deleted_rules == ["galaxy-eventhub-demo-consumer"]
    assert events.remove_targets_calls[0]["ids"] == ["probe"]
    assert sqs.deleted == [
        "galaxy-eventhub-demo-consumer",
        "galaxy-eventhub-demo-consumer-dlq",
    ]
    rows = dsql.tables.get("event_subscription", [])
    assert len(rows) == 1
    assert rows[0]["state"] == "retired"


def test_register_canary_rejected_compensates_fast(
    dsql: FakeDSQL,
    sqs: FakeSqs,
    events: FakeEventBridge,
) -> None:
    """CR-1: EventBridge REJECTED the canary entry (FailedEntryCount > 0) →
    the same TMF-shaped 503 fires IMMEDIATELY (no 20 s window burned) and
    compensation leaves nothing behind: the rule is DELETED and the row
    retired."""
    events.put_events_failed_count = 1
    events.canary_delivered = False  # a rejected entry is delivered nowhere

    with use_caller(OPERATOR), pytest.raises(TmfApiError) as excinfo:
        register_listener(_register_request())
    error = excinfo.value
    assert error.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert error.code == "503"
    assert error.reason == "DeliveryActivationTimeout"
    # Compensation: rule DELETED (ADR-0011), hub-owned queues deleted, row
    # retired — and the probe queue was never polled (fail fast, not timeout).
    assert events.deleted_rules == ["galaxy-eventhub-demo-consumer"]
    assert sqs.receive_calls == []
    rows = dsql.tables.get("event_subscription", [])
    assert len(rows) == 1
    assert rows[0]["state"] == "retired"


def test_register_activation_deadline_uses_the_clock_seam(
    dsql: FakeDSQL,
    sqs: FakeSqs,
    events: FakeEventBridge,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CR-3: the activation deadline is computed through the SAME clock seam
    as ``verify_activation`` (``provisioning._monotonic``). A fake clock
    advanced through a NON-ZERO budget drives the deadline: with a 20 s
    budget and a canary never delivered, stage B consumes exactly the
    budget (4 × 5 s long polls) on the fake clock — instant, and it would
    desynchronize if the deadline used the bare ``time.monotonic()``."""
    from event_hub import provisioning

    class _Clock:
        def __init__(self) -> None:
            self.now = 1000.0

        def monotonic(self) -> float:
            return self.now

        def sleep(self, seconds: float) -> None:
            self.now += seconds

    clock = _Clock()
    monkeypatch.setattr(provisioning, "_monotonic", clock.monotonic)
    monkeypatch.setattr(provisioning, "_sleep", clock.sleep)
    monkeypatch.setenv("GALAXY_EVENTHUB_ACTIVATION_BUDGET_S", "20")
    events.canary_delivered = False  # the canary is never observed

    # Empty long polls advance the fake clock (the real WaitTimeSeconds=5
    # blocks ~5 s).
    real_receive = sqs.receive_message

    def _receive(**kwargs: Any) -> dict[str, Any]:
        result = real_receive(**kwargs)
        if not result.get("Messages"):
            clock.sleep(float(kwargs.get("wait_time_seconds", 5)))
        return result

    monkeypatch.setattr(sqs, "receive_message", _receive)

    start = clock.monotonic()
    with use_caller(OPERATOR), pytest.raises(TmfApiError) as excinfo:
        register_listener(_register_request())
    assert excinfo.value.reason == "DeliveryActivationTimeout"
    # The deadline came from the SEAM: stage B consumed exactly the 20 s
    # budget (4 × 5 s polls) on the fake clock.
    assert clock.monotonic() - start == 20.0
    assert len(sqs.receive_calls) == 4


def test_unregister_then_reregister_with_different_query_converges(
    dsql: FakeDSQL, sqs: FakeSqs, events: FakeEventBridge
) -> None:
    """Spec scenario: re-registration after unregistration with a different
    query succeeds — the rule was REMOVED, so the deterministic name is
    free and the new pattern is what the bus carries."""
    with use_caller(OPERATOR):
        first = register_listener(
            _register_request(
                query="eventType=ProductSpecificationStateChangeEvent", key="key-a"
            )
        )
    assert first.status == 201
    sub_id = first.body["id"]
    with use_caller(OPERATOR):
        gone = unregister_listener(_request("DELETE", f"{BASE}/hub/{sub_id}"))
    assert gone.status == 204
    assert events.deleted_rules == ["galaxy-eventhub-demo-consumer"]
    assert "galaxy-eventhub-demo-consumer" not in events.rules

    with use_caller(OPERATOR):
        second = register_listener(
            _register_request(
                query="eventType=ProductOrderStateChangeEvent", key="key-b"
            )
        )
    assert second.status == 201
    rule = next(iter(events.rules.values()))
    pattern = json.loads(rule["EventPattern"])
    assert pattern == {"detail-type": [{"suffix": ".ProductOrderStateChangeEvent"}]}
    assert [t["Id"] for t in rule["Targets"]] == ["delivery"]


# --------------------------------------------------------------------------
# Handler level: the 503 does NOT consume the idempotency key (ICA-03)
# --------------------------------------------------------------------------


def test_activation_timeout_does_not_consume_the_idempotency_key(
    dsql: FakeDSQL,
    sqs: FakeSqs,
    events: FakeEventBridge,
    vp: FakePolicyClient,
    as_caller: Any,
    moto_table: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The raised TmfApiError propagates through the idempotency gateway as
    an exception (ICA-03), so the key is NOT consumed: the client retries
    with the same key and converges once the bus is healthy."""
    from event_hub import provisioning, subscriptions

    class _Clock:
        def __init__(self) -> None:
            self.now = 1000.0

        def monotonic(self) -> float:
            return self.now

        def sleep(self, seconds: float) -> None:
            self.now += seconds

    clock = _Clock()
    monkeypatch.setattr(provisioning, "_monotonic", clock.monotonic)
    monkeypatch.setattr(provisioning, "_sleep", clock.sleep)
    monkeypatch.setenv("GALAXY_EVENTHUB_ACTIVATION_BUDGET_S", "0")
    events.enabled_after_polls = 100  # never ENABLED → the first call 503s

    as_caller(OPERATOR)
    event = make_api_event(
        method="POST",
        path=f"{BASE}/hub",
        body={"callback": "sqs:demo-consumer", "query": ""},
        headers={"Idempotency-Key": "key-converge"},
    )
    first = subscriptions.handler(event, FakeLambdaContext())
    assert first["statusCode"] == 503
    body = json.loads(first["body"])
    assert body["code"] and body["reason"] == "DeliveryActivationTimeout"

    # The bus is healthy now: the retry with the SAME key converges (the
    # key was not consumed — the rule name is free, the row retired).
    monkeypatch.delenv("GALAXY_EVENTHUB_ACTIVATION_BUDGET_S")
    events.enabled_after_polls = 0
    second = subscriptions.handler(event, FakeLambdaContext())
    assert second["statusCode"] == 201
    # Two inserts: the first attempt's row (retired by compensation) and the
    # retry's new active row — the key was NOT consumed by the 503.
    inserts = dsql.sql_for("INSERT INTO event_subscription")
    assert len(inserts) == 2
    rows = dsql.tables.get("event_subscription", [])
    states = sorted(row["state"] for row in rows)
    assert states == ["active", "retired"]
    assert len(events.rules) == 1
