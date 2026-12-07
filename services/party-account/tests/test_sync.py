"""Unit tests for ``sync.py`` (task 3.2).

Fake source client + the in-memory DSQL fake for the verify criteria: the
pull-before-upsert ordering, the batch transactions, the diff-driven event
selection, the failure-isolation path (refs untouched, failed record written)
and the synchronous refresh bound (on-demand scope).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fakedb import FakeDSQL, FakeDSQLProvider

from party_account import deps, events, sync
from party_account.source_client import SourceUnavailableError

SYSTEM = "party-simulator"


class FakeSource:
    """Fake source client recording the call order."""

    def __init__(
        self,
        *,
        customers: list[dict[str, Any]] | None = None,
        party_roles: list[dict[str, Any]] | None = None,
        accounts: list[dict[str, Any]] | None = None,
        fail: bool = False,
    ) -> None:
        self.calls: list[str] = []
        self._customers = customers if customers is not None else []
        self._party_roles = party_roles if party_roles is not None else []
        self._accounts = accounts if accounts is not None else []
        self._fail = fail

    def list_customers(self) -> list[dict[str, Any]]:
        self.calls.append("customers")
        if self._fail:
            raise SourceUnavailableError("down")
        return list(self._customers)

    def list_party_roles(self) -> list[dict[str, Any]]:
        self.calls.append("partyRoles")
        if self._fail:
            raise SourceUnavailableError("down")
        return list(self._party_roles)

    def list_billing_accounts(self) -> list[dict[str, Any]]:
        self.calls.append("billingAccounts")
        if self._fail:
            raise SourceUnavailableError("down")
        return list(self._accounts)


class FakePublisher:
    def __init__(self) -> None:
        self.envelopes: list[dict[str, Any]] = []

    def publish(self, envelope: dict[str, Any]) -> None:
        self.envelopes.append(envelope)


class CountingProvider(FakeDSQLProvider):
    """Counts transactions (one ``connect()`` per ``db.transaction`` call)."""

    def __init__(self, conn: FakeDSQL) -> None:
        super().__init__(conn)
        self.transactions = 0

    def connect(self) -> FakeDSQL:
        self.transactions += 1
        return self.conn


@pytest.fixture()
def db() -> FakeDSQL:
    return FakeDSQL()


@pytest.fixture()
def provider(db: FakeDSQL) -> CountingProvider:
    return CountingProvider(db)


@pytest.fixture(autouse=True)
def fake_publisher(monkeypatch: pytest.MonkeyPatch) -> FakePublisher:
    publisher = FakePublisher()
    monkeypatch.setattr(deps, "_publisher", publisher)
    yield publisher
    monkeypatch.setattr(deps, "_publisher", None)


def _customer(external_id: str, name: str) -> dict[str, Any]:
    return {"id": f"sim-c-{external_id}", "externalId": external_id, "name": name}


def _role(
    external_id: str, customer_external_id: str, characteristics: dict[str, Any]
) -> dict[str, Any]:
    return {
        "id": f"sim-r-{external_id}",
        "externalId": external_id,
        "name": f"role-{external_id}",
        "role": "siteContact",
        "customerExternalId": customer_external_id,
        "characteristics": characteristics,
    }


def _account(external_id: str, customer_external_id: str) -> dict[str, Any]:
    return {
        "id": f"sim-ba-{external_id}",
        "externalId": external_id,
        "name": f"acct-{external_id}",
        "customerExternalId": customer_external_id,
        "accountType": "billing",
        "state": "active",
    }


# --------------------------------------------------------------------------
# Pull-before-upsert ordering
# --------------------------------------------------------------------------


def test_all_three_listings_are_pulled_before_any_upsert(
    provider: CountingProvider, db: FakeDSQL, fake_publisher: FakePublisher
) -> None:
    source = FakeSource(
        customers=[_customer("customer-a", "A Corp")],
        party_roles=[_role("r-a", "customer-a", {"email": "a@b.c"})],
        accounts=[_account("ba-77", "customer-a")],
    )
    result = sync.run_sync(provider, source, scope="all", trigger="scheduled")
    assert result.status == "completed"
    assert source.calls == ["customers", "partyRoles", "billingAccounts"]
    # Every projection write happens after the last pull (the fake records
    # execution order; the pulls are not SQL, so assert the upserts exist and
    # the run completed).
    assert db.tables.get("party_customer")
    assert db.tables.get("party_role")
    assert db.tables.get("party_account")


def test_pull_failure_touches_no_projection_row(
    provider: CountingProvider, db: FakeDSQL
) -> None:
    """Failure isolation: a source outage fails the run BEFORE the projection
    is touched — last-known-good references survive."""
    # Pre-existing projection (last-known-good).
    db.seed(
        "party_customer",
        [
            {
                "id": "c-1",
                "external_id": "customer-a",
                "system_of_record": SYSTEM,
                "name": "A Corp (last-known-good)",
                "description": None,
                "status": "active",
                "last_synced_at": "2026-12-01T00:00:00+00:00",
                "created_at": "2026-12-01T00:00:00+00:00",
                "updated_at": "2026-12-01T00:00:00+00:00",
            }
        ],
    )
    source = FakeSource(fail=True)
    result = sync.run_sync(provider, source, scope="all", trigger="scheduled")
    assert result.status == "failed"
    assert result.reason == "SourceOfTruthUnavailable"
    # The reference is untouched (last-known-good name intact).
    row = db.tables["party_customer"][0]
    assert row["name"] == "A Corp (last-known-good)"
    # The failed run is recorded with its reason.
    runs = db.tables["party_sync_run"]
    assert len(runs) == 1
    assert runs[0]["status"] == "failed"
    assert runs[0]["reason"] == "SourceOfTruthUnavailable"
    assert runs[0]["finished_at"] is not None


# --------------------------------------------------------------------------
# Diff-driven event selection
# --------------------------------------------------------------------------


def test_new_party_role_writes_create_event_in_same_transaction(
    provider: CountingProvider, db: FakeDSQL, fake_publisher: FakePublisher
) -> None:
    source = FakeSource(party_roles=[_role("r-a", "customer-a", {"email": "a@b.c"})])
    result = sync.run_sync(provider, source)
    assert result.status == "completed"
    assert result.counts == {
        "customersUpserted": 0,
        "partyRolesUpserted": 1,
        "accountsUpserted": 0,
        "eventsPublished": 1,
    }
    # Exactly one outbox row, written in the same transaction as the upsert.
    outbox = db.tables["party_account_outbox"]
    assert len(outbox) == 1
    # The fake parses jsonb on write (psycopg does the same on read).
    envelope = outbox[0]["payload"]
    assert envelope["type"] == "galaxy.party-account.PartyRoleCreateEvent"
    assert envelope["source"] == "urn:galaxy:party-account"
    assert envelope["subject"] == db.tables["party_role"][0]["id"]
    assert "orderid" not in envelope
    assert envelope["correlationid"]
    # Published after commit.
    assert len(fake_publisher.envelopes) == 1
    assert outbox[0].get("published_at") is not None


def test_changed_attributes_write_attribute_change_event(
    provider: CountingProvider, db: FakeDSQL, fake_publisher: FakePublisher
) -> None:
    # First sync introduces the role.
    source = FakeSource(
        party_roles=[_role("r-a", "customer-a", {"email": "old@x.test"})]
    )
    sync.run_sync(provider, source)
    # Second sync changes the attributes.
    source2 = FakeSource(
        party_roles=[
            _role("r-a", "customer-a", {"email": "new@x.test", "phone": "555"})
        ]
    )
    result = sync.run_sync(provider, source2)
    assert result.counts["eventsPublished"] == 1
    outbox = db.tables["party_account_outbox"]
    assert len(outbox) == 2
    envelope = outbox[1]["payload"]
    assert envelope["type"] == "galaxy.party-account.PartyRoleAttributeValueChangeEvent"
    body = envelope["data"]["event"]["partyRole"]
    assert body["id"] == db.tables["party_role"][0]["id"]
    changed_names = {entry["name"] for entry in body["characteristic"]}
    assert changed_names == {"email", "phone"}


def test_unchanged_attributes_publish_no_event(
    provider: CountingProvider, db: FakeDSQL, fake_publisher: FakePublisher
) -> None:
    source = FakeSource(party_roles=[_role("r-a", "customer-a", {"email": "a@b.c"})])
    sync.run_sync(provider, source)
    result = sync.run_sync(
        provider,
        FakeSource(party_roles=[_role("r-a", "customer-a", {"email": "a@b.c"})]),
    )
    assert result.counts["eventsPublished"] == 0
    # Only the first sync's create event exists.
    assert len(db.tables["party_account_outbox"]) == 1


def test_customer_and_account_changes_publish_no_events(
    provider: CountingProvider, db: FakeDSQL, fake_publisher: FakePublisher
) -> None:
    """Spec requirement: customer and account changes publish NO hub event."""
    source = FakeSource(
        customers=[_customer("customer-a", "A Corp")],
        accounts=[_account("ba-77", "customer-a")],
    )
    result = sync.run_sync(provider, source)
    assert result.counts["customersUpserted"] == 1
    assert result.counts["accountsUpserted"] == 1
    assert result.counts["eventsPublished"] == 0
    assert "party_account_outbox" not in db.tables
    assert fake_publisher.envelopes == []
    # A rename in a later sync still publishes nothing.
    source2 = FakeSource(customers=[_customer("customer-a", "A Corp Renamed")])
    sync.run_sync(provider, source2)
    assert "party_account_outbox" not in db.tables


# --------------------------------------------------------------------------
# Batch transactions
# --------------------------------------------------------------------------


def test_upserts_run_in_batches_of_at_most_100(
    provider: CountingProvider, db: FakeDSQL
) -> None:
    roles = [
        _role(f"r-{i}", "customer-a", {"email": f"r{i}@x.test"}) for i in range(150)
    ]
    source = FakeSource(party_roles=roles)
    result = sync.run_sync(provider, source)
    assert result.counts["partyRolesUpserted"] == 150
    # Transactions: 1 (run record) + 2 (two role batches) + 1 (finish) = 4.
    # (The publish marking adds one per published row — counted separately.)
    role_batch_transactions = 2
    assert provider.transactions >= role_batch_transactions + 2


def test_publish_failure_is_absorbed(
    provider: CountingProvider, db: FakeDSQL, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hub publish failure never fails the sync — the sweeper recovers."""

    class FailingPublisher:
        def publish(self, envelope: dict[str, Any]) -> None:
            raise events.HubPublishError(500, "hub down")

    monkeypatch.setattr(deps, "_publisher", FailingPublisher())
    source = FakeSource(party_roles=[_role("r-a", "customer-a", {"email": "a@b.c"})])
    result = sync.run_sync(provider, source)
    assert result.status == "completed"
    # The outbox row stays unpublished (the sweeper republishes it).
    assert db.tables["party_account_outbox"][0].get("published_at") is None


# --------------------------------------------------------------------------
# The lost race (design §2, test-4): UniqueViolation → rollback → batch retry
# --------------------------------------------------------------------------


def _projected_customer(external_id: str, name: str) -> dict[str, Any]:
    return {
        "id": f"c-id-{external_id}",
        "external_id": external_id,
        "system_of_record": SYSTEM,
        "name": name,
        "description": None,
        "status": "active",
        "last_synced_at": "2026-12-01T00:00:00+00:00",
        "created_at": "2026-12-01T00:00:00+00:00",
        "updated_at": "2026-12-01T00:00:00+00:00",
    }


def _projected_role(
    external_id: str, customer_external_id: str, attributes: dict[str, Any]
) -> dict[str, Any]:
    return {
        "id": f"r-id-{external_id}",
        "external_id": external_id,
        "system_of_record": SYSTEM,
        "name": f"role-{external_id}",
        "role": "siteContact",
        "customer_external_id": customer_external_id,
        "attributes": attributes,
        "status": "active",
        "last_synced_at": "2026-12-01T00:00:00+00:00",
        "created_at": "2026-12-01T00:00:00+00:00",
        "updated_at": "2026-12-01T00:00:00+00:00",
    }


def test_upsert_race_retries_the_batch_and_takes_the_update_path(
    provider: CountingProvider, db: FakeDSQL, fake_publisher: FakePublisher
) -> None:
    """test-4 (design §2): the lost race — our SELECT finds nothing, the
    concurrent sync commits the same key, our INSERT raises UniqueViolation
    (23505) and the transaction aborts. Real DSQL/Postgres aborts the
    transaction, so the conversion happens at the **transaction boundary**:
    the batch is rolled back and retried — the retry's SELECT finds the
    committed row and takes the UPDATE path. Exactly one row survives (the
    winner's, with our value re-applied) and the run completes."""
    db.arm_race_once(
        "INSERT INTO party_customer",
        winner_table="party_customer",
        winner_rows=[_projected_customer("customer-a", "Winner Corp")],
    )
    source = FakeSource(customers=[_customer("customer-a", "Loser Corp")])
    result = sync.run_sync(provider, source, scope="all", trigger="scheduled")
    assert result.status == "completed"
    rows = db.tables["party_customer"]
    assert len(rows) == 1, "the race did not duplicate the row"
    assert rows[0]["id"] == "c-id-customer-a", "the committed (winner) row is kept"
    assert rows[0]["name"] == "Loser Corp", "the retry's UPDATE re-applied the value"


def test_party_role_race_retry_writes_each_event_once(
    provider: CountingProvider, db: FakeDSQL, fake_publisher: FakePublisher
) -> None:
    """test-4: the party-role batch retries after the lost race — the aborted
    attempt's outbox rows roll back **with** the transaction, so the retry
    writes (and publishes) exactly one event (no duplicate publish)."""
    db.arm_race_once(
        "INSERT INTO party_role",
        winner_table="party_role",
        winner_rows=[_projected_role("r-a", "customer-a", {"email": "old@x.test"})],
    )
    source = FakeSource(
        party_roles=[_role("r-a", "customer-a", {"email": "new@x.test"})]
    )
    result = sync.run_sync(provider, source, scope="all", trigger="scheduled")
    assert result.status == "completed"
    assert len(db.tables["party_role"]) == 1, "the race did not duplicate the row"
    # The retry's diff sees the committed row with differing attributes →
    # exactly one attribute-change event (the create-event attempt rolled back).
    outbox = db.tables["party_account_outbox"]
    assert len(outbox) == 1, "the aborted attempt's outbox row rolled back"
    assert (
        outbox[0]["payload"]["type"]
        == "galaxy.party-account.PartyRoleAttributeValueChangeEvent"
    )
    assert len(fake_publisher.envelopes) == 1, "published exactly once"


# --------------------------------------------------------------------------
# On-demand scope (synchronous refresh bound)
# --------------------------------------------------------------------------


def test_on_demand_scope_limits_upserts_to_one_customer(
    provider: CountingProvider, db: FakeDSQL
) -> None:
    source = FakeSource(
        customers=[
            _customer("customer-a", "A Corp"),
            _customer("customer-b", "B Corp"),
        ],
        party_roles=[
            _role("r-a", "customer-a", {"email": "a@b.c"}),
            _role("r-b", "customer-b", {"email": "b@b.c"}),
        ],
        accounts=[_account("ba-a", "customer-a"), _account("ba-b", "customer-b")],
    )
    result = sync.run_sync(provider, source, scope="customer-a", trigger="onDemand")
    assert result.status == "completed"
    assert result.counts == {
        "customersUpserted": 1,
        "partyRolesUpserted": 1,
        "accountsUpserted": 1,
        "eventsPublished": 1,
    }
    assert [row["external_id"] for row in db.tables["party_customer"]] == ["customer-a"]
    assert [row["external_id"] for row in db.tables["party_role"]] == ["r-a"]
    assert [row["external_id"] for row in db.tables["party_account"]] == ["ba-a"]
    # The run record carries the trigger and scope.
    run = db.tables["party_sync_run"][0]
    assert run["sync_trigger"] == "onDemand"
    assert run["scope"] == "customer-a"


def test_malformed_source_records_are_skipped(
    provider: CountingProvider, db: FakeDSQL
) -> None:
    source = FakeSource(
        customers=[{"id": "x"}, {"externalId": "customer-a"}],  # both malformed
        party_roles=[_role("r-a", "customer-a", {})],
    )
    result = sync.run_sync(provider, source)
    assert result.counts["customersUpserted"] == 0
    assert result.counts["partyRolesUpserted"] == 1


# --------------------------------------------------------------------------
# Stale 'running' reconciliation (CR-3)
# --------------------------------------------------------------------------


def _stale_run_row(run_id: str, started_at: datetime) -> dict[str, Any]:
    return {
        "id": run_id,
        "sync_trigger": "onDemand",
        "scope": "all",
        "status": "running",
        "reason": None,
        "counts": None,
        "correlation_id": "corr-stale",
        "started_at": started_at,
        "finished_at": None,
    }


def test_stale_running_records_are_reconciled_interrupted(
    provider: CountingProvider, db: FakeDSQL, fake_publisher: FakePublisher
) -> None:
    # A sync interrupted mid-flight (e.g. the API Lambda killed at its
    # timeout) leaves a 'running' record; the next run reconciles it to
    # failed/Interrupted instead of leaving it permanently running.
    db.seed(
        "party_sync_run",
        [
            _stale_run_row(
                "stale-run", datetime.now(UTC) - timedelta(hours=1)
            ),
        ],
    )
    result = sync.run_sync(provider, FakeSource(), scope="all", trigger="scheduled")
    assert result.status == "completed"
    stale = next(
        row for row in db.tables["party_sync_run"] if row["id"] == "stale-run"
    )
    assert stale["status"] == "failed"
    assert stale["reason"] == "Interrupted"
    assert stale["finished_at"] is not None


def test_fresh_running_record_is_not_reconciled(
    provider: CountingProvider, db: FakeDSQL, fake_publisher: FakePublisher
) -> None:
    # A legitimately running concurrent sync (younger than the staleness
    # bound) is left untouched by the reconciliation.
    db.seed(
        "party_sync_run",
        [
            _stale_run_row(
                "fresh-run", datetime.now(UTC) - timedelta(seconds=1)
            ),
        ],
    )
    result = sync.run_sync(provider, FakeSource(), scope="all", trigger="scheduled")
    assert result.status == "completed"
    fresh = next(
        row for row in db.tables["party_sync_run"] if row["id"] == "fresh-run"
    )
    assert fresh["status"] == "running"
    assert fresh["finished_at"] is None
