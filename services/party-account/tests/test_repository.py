"""Unit tests for ``repository.py`` (task 2.2).

Driven against the in-memory DSQL fake (``fakedb.FakeDSQL``) for the verify
criteria: the upsert race handling (``UniqueViolation`` propagates to the
transaction boundary — test-4; the batch retry is ``test_sync.py``), the
row-filter narrowing, the ANY-lookups and the conditional publish mark — plus
the collection paging/filters, the interaction and sync-run work functions.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest
from fakedb import FakeDSQL

from party_account import repository

SYSTEM = "party-simulator"


@pytest.fixture()
def db() -> FakeDSQL:
    return FakeDSQL()


def _customer_row(external_id: str, name: str = "Acme", **extra: Any) -> dict[str, Any]:
    return {
        "id": f"c-id-{external_id}",
        "external_id": external_id,
        "system_of_record": SYSTEM,
        "name": name,
        "description": None,
        "status": "active",
        "last_synced_at": datetime.now(UTC),
        "created_at": datetime.now(UTC),
        "updated_at": datetime.now(UTC),
        **extra,
    }


def _role_row(
    external_id: str,
    customer_external_id: str,
    attributes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": f"r-id-{external_id}",
        "external_id": external_id,
        "system_of_record": SYSTEM,
        "name": f"role-{external_id}",
        "role": "siteContact",
        "customer_external_id": customer_external_id,
        "attributes": attributes if attributes is not None else {"email": "a@b.c"},
        "status": "active",
        "last_synced_at": datetime.now(UTC),
        "created_at": datetime.now(UTC),
        "updated_at": datetime.now(UTC),
    }


def _account_row(external_id: str, customer_external_id: str) -> dict[str, Any]:
    return {
        "id": f"a-id-{external_id}",
        "external_id": external_id,
        "system_of_record": SYSTEM,
        "name": f"acct-{external_id}",
        "account_type": "billing",
        "state": "active",
        "customer_external_id": customer_external_id,
        "last_synced_at": datetime.now(UTC),
        "created_at": datetime.now(UTC),
        "updated_at": datetime.now(UTC),
    }


# --------------------------------------------------------------------------
# Upserts + the race conversion
# --------------------------------------------------------------------------


def test_upsert_customer_creates_when_absent(db: FakeDSQL) -> None:
    row, created = repository.upsert_customer(
        db,
        system_of_record=SYSTEM,
        external_id="ext-cust-9",
        name="Acme Enterprises",
        description=None,
        status="active",
    )
    assert created is True
    assert row["external_id"] == "ext-cust-9"
    assert row["name"] == "Acme Enterprises"
    assert len(db.tables["party_customer"]) == 1


def test_upsert_customer_updates_when_projected(db: FakeDSQL) -> None:
    db.seed("party_customer", [_customer_row("ext-cust-9", name="Old Name")])
    row, created = repository.upsert_customer(
        db,
        system_of_record=SYSTEM,
        external_id="ext-cust-9",
        name="New Name",
        description=None,
        status="active",
    )
    assert created is False
    assert row["name"] == "New Name"
    assert len(db.tables["party_customer"]) == 1  # no second row


def test_upsert_customer_unique_violation_propagates(db: FakeDSQL) -> None:
    """The lost race (design §2, test-4): the INSERT raises UniqueViolation
    (another transaction committed the same key first). Real DSQL/Postgres
    **aborts** the transaction on 23505, so the work function does NOT convert
    to the UPDATE path inside the aborted transaction (a follow-up statement
    would raise InFailedSqlTransaction) — the violation propagates to the
    transaction boundary, where the batch is rolled back and retried
    (``sync._batch_transaction``); the retry's SELECT finds the committed row
    and takes the UPDATE path."""
    db._unique_violation_on = "INSERT INTO party_customer"
    with pytest.raises(psycopg.errors.UniqueViolation):
        repository.upsert_customer(
            db,
            system_of_record=SYSTEM,
            external_id="ext-cust-9",
            name="Loser",
            description=None,
            status="active",
        )
    assert db.tables.get("party_customer", []) == [], "nothing is stored"


def test_upsert_party_role_roundtrip_and_attributes(db: FakeDSQL) -> None:
    row, created = repository.upsert_party_role(
        db,
        system_of_record=SYSTEM,
        external_id="ext-party-3",
        name="Site Contact",
        role="siteContact",
        customer_external_id="customer-a",
        attributes={"email": "contact@acme.test", "phone": "555"},
        status="active",
    )
    assert created is True
    assert row["attributes"] == {"email": "contact@acme.test", "phone": "555"}
    # The attributes jsonb round-trips as a dict (psycopg deserializes jsonb).
    row2, created2 = repository.upsert_party_role(
        db,
        system_of_record=SYSTEM,
        external_id="ext-party-3",
        name="Site Contact",
        role="siteContact",
        customer_external_id="customer-a",
        attributes={"email": "new@acme.test"},
        status="active",
    )
    assert created2 is False
    assert row2["attributes"] == {"email": "new@acme.test"}


def test_upsert_account_roundtrip(db: FakeDSQL) -> None:
    row, created = repository.upsert_account(
        db,
        system_of_record=SYSTEM,
        external_id="ba-77",
        name="Acme Billing",
        account_type="billing",
        state="active",
        customer_external_id="customer-a",
    )
    assert created is True
    assert row["external_id"] == "ba-77"


# --------------------------------------------------------------------------
# Direct-item reads
# --------------------------------------------------------------------------


def test_get_by_id_and_external_id(db: FakeDSQL) -> None:
    db.seed("party_customer", [_customer_row("ext-cust-9")])
    db.seed("party_role", [_role_row("ext-party-3", "customer-a")])
    db.seed("party_account", [_account_row("ba-77", "customer-a")])

    assert repository.get_customer_by_id(db, "c-id-ext-cust-9") is not None
    assert repository.get_customer_by_id(db, "missing") is None
    assert repository.customers_by_external_id(db, "ext-cust-9") != []
    assert repository.customers_by_external_id(db, "nope") == []
    assert repository.get_party_role_by_id(db, "r-id-ext-party-3") is not None
    assert repository.party_roles_by_external_id(db, "ext-party-3") != []
    assert repository.get_account_by_id(db, "a-id-ba-77") is not None
    assert repository.accounts_by_external_id(db, "ba-77") != []


def test_external_id_lookups_return_every_system_of_record_match(
    db: FakeDSQL,
) -> None:
    # CR-2: the same external id may exist under two systems of record
    # (UNIQUE is (system_of_record, external_id)) — the lookup returns BOTH
    # rows (deterministically ordered), never an arbitrary single pick.
    db.seed(
        "party_customer",
        [
            _customer_row("ext-dup", system_of_record="cosmos", id="c-1"),
            _customer_row("ext-dup", system_of_record="oso", id="c-2"),
        ],
    )
    rows = repository.customers_by_external_id(db, "ext-dup")
    assert len(rows) == 2
    assert [row["system_of_record"] for row in rows] == ["cosmos", "oso"]


# --------------------------------------------------------------------------
# Collection row-filter narrowing (the delivered ICA-09 pattern)
# --------------------------------------------------------------------------


def test_customer_collection_row_filter_narrows_to_assigned(db: FakeDSQL) -> None:
    db.seed(
        "party_customer",
        [
            _customer_row("customer-a", name="A Corp"),
            _customer_row("customer-b", name="B Corp"),
            _customer_row("customer-c", name="C Corp"),
        ],
    )
    total, rows = repository.list_customers(db, row_filter=["customer-a"])
    assert total == 1
    assert [row["external_id"] for row in rows] == ["customer-a"]

    total, rows = repository.list_customers(db, row_filter=["customer-a", "customer-c"])
    assert total == 2
    assert {row["external_id"] for row in rows} == {"customer-a", "customer-c"}

    # No row-filter (admin/M2M): everything.
    total, rows = repository.list_customers(db)
    assert total == 3


def test_party_role_and_account_row_filter_on_customer_key(db: FakeDSQL) -> None:
    db.seed(
        "party_role",
        [
            _role_row("r-a", "customer-a"),
            _role_row("r-b", "customer-b"),
        ],
    )
    db.seed(
        "party_account",
        [
            _account_row("ba-a", "customer-a"),
            _account_row("ba-b", "customer-b"),
        ],
    )
    _, roles = repository.list_party_roles(db, row_filter=["customer-a"])
    assert [row["external_id"] for row in roles] == ["r-a"]
    _, accounts = repository.list_accounts(db, row_filter=["customer-a"])
    assert [row["external_id"] for row in accounts] == ["ba-a"]


def test_collection_filters_and_paging(db: FakeDSQL) -> None:
    for index in range(5):
        db.seed(
            "party_customer",
            [_customer_row(f"customer-{index}", name=f"Corp {index}")],
        )
    total, rows = repository.list_customers(db, offset=0, limit=2)
    assert total == 5
    assert len(rows) == 2
    total, rows = repository.list_customers(db, offset=2, limit=10)
    assert len(rows) == 3
    _, rows = repository.list_customers(db, name="Corp 3")
    assert [row["external_id"] for row in rows] == ["customer-3"]
    _, rows = repository.list_customers(db, external_id="customer-1")
    assert [row["external_id"] for row in rows] == ["customer-1"]


def test_party_role_collection_filters(db: FakeDSQL) -> None:
    db.seed(
        "party_role", [_role_row("r-a", "customer-a"), _role_row("r-b", "customer-b")]
    )
    _, rows = repository.list_party_roles(db, customer_external_id="customer-b")
    assert [row["external_id"] for row in rows] == ["r-b"]
    _, rows = repository.list_party_roles(db, external_id="r-a")
    assert [row["external_id"] for row in rows] == ["r-a"]


# --------------------------------------------------------------------------
# Resolution ANY-lookups (optionally row-filtered — TM-PA-02)
# --------------------------------------------------------------------------


def test_party_roles_by_external_ids(db: FakeDSQL) -> None:
    db.seed(
        "party_role",
        [
            _role_row("r-a", "customer-a"),
            _role_row("r-b", "customer-b"),
            _role_row("r-c", "customer-a"),
        ],
    )
    rows = repository.party_roles_by_external_ids(db, ["r-a", "r-b", "r-unknown"])
    assert {row["external_id"] for row in rows} == {"r-a", "r-b"}

    # Row-filtered (a PM resolving on the sync REST path): the match outside
    # the assigned scope is not returned → the handler reports notFound.
    rows = repository.party_roles_by_external_ids(
        db, ["r-a", "r-b"], row_filter=["customer-a"]
    )
    assert [row["external_id"] for row in rows] == ["r-a"]


def test_accounts_by_external_ids_with_row_filter(db: FakeDSQL) -> None:
    db.seed(
        "party_account",
        [_account_row("ba-a", "customer-a"), _account_row("ba-b", "customer-b")],
    )
    rows = repository.accounts_by_external_ids(db, ["ba-a", "ba-b"])
    assert {row["external_id"] for row in rows} == {"ba-a", "ba-b"}
    rows = repository.accounts_by_external_ids(
        db, ["ba-a", "ba-b"], row_filter=["customer-b"]
    )
    assert [row["external_id"] for row in rows] == ["ba-b"]


def test_existing_party_roles_keyed_by_external_id(db: FakeDSQL) -> None:
    db.seed(
        "party_role",
        [
            _role_row("r-a", "customer-a", attributes={"email": "old@x.test"}),
            _role_row("r-b", "customer-b"),
        ],
    )
    existing = repository.existing_party_roles(db, SYSTEM, ["r-a", "r-b", "r-x"])
    assert set(existing) == {"r-a", "r-b"}
    assert existing["r-a"]["attributes"] == {"email": "old@x.test"}


# --------------------------------------------------------------------------
# Interactions
# --------------------------------------------------------------------------


def test_insert_and_list_interactions(db: FakeDSQL) -> None:
    timestamp = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    interaction_id = repository.insert_interaction(
        db,
        party_external_id="p-3",
        order_id="po-5",
        interaction_type="query",
        timestamp=timestamp,
        content="Where is the install?",
        recorded_by="user-1",
    )
    assert interaction_id

    total, rows = repository.list_interactions(db, party_external_id="p-3")
    assert total == 1
    assert rows[0]["id"] == interaction_id
    assert rows[0]["type"] == "query"
    assert rows[0]["order_id"] == "po-5"

    total, rows = repository.list_interactions(db, order_id="po-5")
    assert total == 1
    total, rows = repository.list_interactions(db, order_id="po-99")
    assert total == 0

    # Paging.
    for index in range(3):
        repository.insert_interaction(
            db,
            party_external_id="p-3",
            order_id=None,
            interaction_type="note",
            timestamp=timestamp,
            content=f"note {index}",
            recorded_by="user-1",
        )
    total, rows = repository.list_interactions(db, party_external_id="p-3", limit=2)
    assert total == 4
    assert len(rows) == 2


def test_get_interaction_by_id(db: FakeDSQL) -> None:
    interaction_id = repository.insert_interaction(
        db,
        party_external_id="p-3",
        order_id=None,
        interaction_type="call",
        timestamp=datetime.now(UTC),
        content="ring ring",
        recorded_by="user-1",
    )
    assert repository.get_interaction_by_id(db, interaction_id) is not None
    assert repository.get_interaction_by_id(db, "missing") is None


# --------------------------------------------------------------------------
# Sync-run records
# --------------------------------------------------------------------------


def test_sync_run_lifecycle(db: FakeDSQL) -> None:
    run_id = repository.insert_sync_run(
        db, sync_trigger="scheduled", scope="all", correlation_id="corr-1"
    )
    run = repository.get_sync_run_by_id(db, run_id)
    assert run is not None
    assert run["status"] == "running"
    assert run["sync_trigger"] == "scheduled"

    repository.finish_sync_run(
        db, run_id, status="completed", counts={"customersUpserted": 2}
    )
    run = repository.get_sync_run_by_id(db, run_id)
    assert run is not None
    assert run["status"] == "completed"
    assert run["counts"] == {"customersUpserted": 2}
    assert run["finished_at"] is not None

    run_id2 = repository.insert_sync_run(
        db, sync_trigger="onDemand", scope="customer-a", correlation_id=None
    )
    repository.finish_sync_run(
        db, run_id2, status="failed", reason="SourceOfTruthUnavailable"
    )
    run = repository.get_sync_run_by_id(db, run_id2)
    assert run is not None
    assert run["status"] == "failed"
    assert run["reason"] == "SourceOfTruthUnavailable"
    assert run["counts"] is None


def test_list_sync_runs_filters_and_ordering(db: FakeDSQL) -> None:
    for index in range(3):
        run_id = repository.insert_sync_run(
            db,
            sync_trigger="scheduled" if index % 2 == 0 else "onDemand",
            scope="all",
            correlation_id=None,
        )
        repository.finish_sync_run(db, run_id, status="completed")
    total, rows = repository.list_sync_runs(db)
    assert total == 3
    total, rows = repository.list_sync_runs(db, sync_trigger="onDemand")
    assert total == 1
    total, rows = repository.list_sync_runs(db, status="completed")
    assert total == 3
    # Newest-first stable paging.
    _, rows = repository.list_sync_runs(db, limit=2)
    assert len(rows) == 2


def test_list_sync_runs_paging_is_tie_broken_on_id(db: FakeDSQL) -> None:
    # CR-6: two runs started at the same instant must not swap across page
    # boundaries — the ``id DESC`` tie-breaker makes the order deterministic.
    same_instant = datetime.now(UTC)
    for run_id in ("run-b", "run-a", "run-c"):
        db.seed(
            "party_sync_run",
            [
                {
                    "id": run_id,
                    "sync_trigger": "scheduled",
                    "scope": "all",
                    "status": "completed",
                    "reason": None,
                    "counts": None,
                    "correlation_id": None,
                    "started_at": same_instant,
                    "finished_at": same_instant,
                }
            ],
        )
    _, first = repository.list_sync_runs(db, limit=2)
    _, second = repository.list_sync_runs(db, offset=2, limit=2)
    ids = [row["id"] for row in first] + [row["id"] for row in second]
    assert ids == ["run-c", "run-b", "run-a"]  # id DESC tie-break
    assert len(set(ids)) == 3  # no duplicate or skipped record across pages


# --------------------------------------------------------------------------
# The conditional outbox publish mark
# --------------------------------------------------------------------------


def test_mark_outbox_published_is_conditional(db: FakeDSQL) -> None:
    db.seed(
        "party_account_outbox",
        [
            {
                "id": "row-1",
                "aggregate_id": "r-id-ext-party-3",
                "event_type": "PartyRoleCreateEvent",
                "payload": {},
                "created_at": datetime.now(UTC),
                "published_at": None,
            },
            {
                "id": "row-2",
                "aggregate_id": "r-id-ext-party-3",
                "event_type": "PartyRoleCreateEvent",
                "payload": {},
                "created_at": datetime.now(UTC),
                "published_at": datetime.now(UTC),  # already published
            },
        ],
    )
    repository.mark_outbox_published(db, "row-1")
    by_id = {row["id"]: row for row in db.tables["party_account_outbox"]}
    assert by_id["row-1"]["published_at"] is not None
    # The conditional UPDATE only touches unpublished rows: the statement is
    # parameterized and carries the published_at IS NULL guard.
    marks = db.sql_for("UPDATE party_account_outbox")
    assert marks
    sql, params = marks[-1]
    assert "WHERE id = %s AND published_at IS NULL" in sql
    assert params == ("row-1",)
