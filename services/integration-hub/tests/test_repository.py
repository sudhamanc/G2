"""Repository tests (task 2.2, design §2.1/§2.4).

Three verify layers:

1. **Every work function** against the in-memory fake
   (``tests/fakedb.py``) through the real
   :func:`galaxy_common.db.transaction` wrapper — registry
   create/patch/delete with the entry+version-row pair (D6), mapping CRUD
   and the activation transaction (§2.4), openapi metadata insert with
   per-system version assignment, the ``hub_caller`` point read, the health
   due-query and the single-row health update;
2. **Parameter binding** — every value is a bound parameter and never
   interpolated into SQL text (sentinel values never appear in a statement;
   placeholder counts match bound params);
3. **Activation serialization** — two concurrent activations of the same
   mapping serialize through the OCC retry: one wins, the loser's
   transaction conflicts (40001), retries and re-reads the winner's
   committed state before re-evaluating.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from galaxy_common.db import transaction

from integration_hub import repository as repo
from integration_hub.repository import ActivationOutcome

from .fakedb import FakeDSQL, FakeProvider, UniqueViolationError


def _no_sleep(_delay: float) -> None:
    return None


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------


def _entry(system_id: str = "cosmos", **overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": system_id,
        "name": "Cosmos",
        "description": None,
        "kind": "fulfillment",
        "mode": "simulator",
        "base_url": "https://cosmos-sim.test",
        "auth": {
            "type": "oauth2-client-credentials",
            "tokenUrl": "https://cosmos-sim.test/oauth/token",
            "scopes": ["fulfillment"],
            "secretArn": "arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/integration-hub/registry/cosmos/oauth2",
        },
        "callback": {
            "mode": "webhook",
            "verification": "hmac-sha256",
            "secretArn": "arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/integration-hub/registry/cosmos/callback-hmac",
        },
        "timeouts": {"connectMs": 3000, "readMs": 15000},
        "retry": {
            "maxAttempts": 5,
            "initialInterval": "PT2S",
            "backoffCoefficient": 2.0,
            "maxInterval": "PT5M",
        },
        "rate_limit": {"requestsPerSecond": 10, "burst": 20},
        "operations": [
            {
                "name": "activateService",
                "method": "POST",
                "path": "/services/activations",
                "completion": "callback",
                "externalRefPath": "$.activationId",
            }
        ],
        "health": {"path": "/health", "intervalMinutes": 5},
        "queue": None,
    }
    entry.update(overrides)
    return entry


def _db_with_system(system_id: str = "cosmos") -> FakeDSQL:
    db = FakeDSQL()
    transaction(
        lambda conn: repo.insert_system(conn, entry=_entry(system_id), actor="actor-1"),
        provider=FakeProvider(db),
        sleep=_no_sleep,
    )
    return db


def _seed_mapping(db: FakeDSQL, mapping_id: str = "m1", versions: int = 3) -> None:
    """Seed one active v1 + (versions-1) proposed versions."""
    for version in range(1, versions + 1):
        status = "active" if version == 1 else "proposed"
        db.seed(
            "hub_mapping",
            {
                "id": mapping_id,
                "version": version,
                "system_id": "cosmos",
                "direction": "request",
                "status": status,
                "expression": f"$expr{version}",
                "description": None,
                "created_by": "actor-1",
                "created_at": datetime.now(UTC),
                "activated_at": datetime.now(UTC) if status == "active" else None,
                "retired_at": None,
            },
        )


# --------------------------------------------------------------------------
# 1. Registry work functions
# --------------------------------------------------------------------------


def test_insert_system_writes_entry_and_created_version_row() -> None:
    db = _db_with_system()
    system = repo.load_system(db, "cosmos")
    assert system is not None
    assert system["kind"] == "fulfillment"
    assert system["current_version"] == 1
    assert system["auth"]["type"] == "oauth2-client-credentials"
    assert system["operations"][0]["name"] == "activateService"
    versions = repo.list_system_versions(db, system_id="cosmos")
    assert len(versions) == 1
    assert versions[0]["action"] == "created"
    assert versions[0]["actor"] == "actor-1"
    assert versions[0]["version"] == 1
    assert versions[0]["snapshot"]["id"] == "cosmos"


def test_insert_system_duplicate_id_raises_unique_violation() -> None:
    db = _db_with_system()
    with pytest.raises(UniqueViolationError):
        transaction(
            lambda conn: repo.insert_system(
                conn, entry=_entry("cosmos"), actor="actor-2"
            ),
            provider=FakeProvider(db),
            sleep=_no_sleep,
        )


def test_update_system_increments_version_and_writes_audit_row() -> None:
    db = _db_with_system()
    ok = transaction(
        lambda conn: repo.update_system(
            conn,
            system_id="cosmos",
            fields={"mode": "live", "baseUrl": "https://cosmos.vendor.test"},
            actor="actor-2",
        ),
        provider=FakeProvider(db),
        sleep=_no_sleep,
    )
    assert ok is True
    system = repo.load_system(db, "cosmos")
    assert system is not None
    assert system["mode"] == "live"
    assert system["base_url"] == "https://cosmos.vendor.test"
    assert system["current_version"] == 2
    versions = repo.list_system_versions(db, system_id="cosmos")
    assert [v["version"] for v in versions] == [2, 1]  # newest first
    assert versions[0]["action"] == "updated"
    assert versions[0]["actor"] == "actor-2"
    assert sorted(versions[0]["changed_fields"]) == ["baseUrl", "mode"]
    assert versions[0]["snapshot"]["mode"] == "live"


def test_update_system_unknown_id_returns_false() -> None:
    db = FakeDSQL()
    ok = transaction(
        lambda conn: repo.update_system(
            conn, system_id="ghost", fields={"name": "x"}, actor="a"
        ),
        provider=FakeProvider(db),
        sleep=_no_sleep,
    )
    assert ok is False


def test_update_system_rejects_empty_patch() -> None:
    db = _db_with_system()
    with pytest.raises(ValueError):
        transaction(
            lambda conn: repo.update_system(
                conn, system_id="cosmos", fields={}, actor="a"
            ),
            provider=FakeProvider(db),
            sleep=_no_sleep,
        )


def test_soft_delete_system_writes_deleted_version_row() -> None:
    db = _db_with_system()
    ok = transaction(
        lambda conn: repo.soft_delete_system(conn, system_id="cosmos", actor="actor-3"),
        provider=FakeProvider(db),
        sleep=_no_sleep,
    )
    assert ok is True
    assert repo.load_system(db, "cosmos") is None  # live reads filter deleted
    versions = repo.list_system_versions(db, system_id="cosmos")
    assert versions[0]["action"] == "deleted"
    assert versions[0]["actor"] == "actor-3"
    # The audit snapshot keeps the entry content (no secret values — ARNs only).
    assert versions[0]["snapshot"]["id"] == "cosmos"


def test_soft_delete_twice_returns_false() -> None:
    db = _db_with_system()
    transaction(
        lambda conn: repo.soft_delete_system(conn, system_id="cosmos", actor="a"),
        provider=FakeProvider(db),
        sleep=_no_sleep,
    )
    ok = transaction(
        lambda conn: repo.soft_delete_system(conn, system_id="cosmos", actor="a"),
        provider=FakeProvider(db),
        sleep=_no_sleep,
    )
    assert ok is False


def test_list_systems_filters_and_paginates() -> None:
    db = FakeDSQL()
    transaction(
        lambda conn: [
            repo.insert_system(conn, entry=_entry("a", kind="fulfillment"), actor="x"),
            repo.insert_system(conn, entry=_entry("b", kind="billing"), actor="x"),
            repo.insert_system(
                conn, entry=_entry("c", kind="fulfillment", mode="live"), actor="x"
            ),
        ],
        provider=FakeProvider(db),
        sleep=_no_sleep,
    )
    assert [s["id"] for s in repo.list_systems(db)] == ["a", "b", "c"]
    assert [s["id"] for s in repo.list_systems(db, kind="fulfillment")] == ["a", "c"]
    assert [s["id"] for s in repo.list_systems(db, mode="live")] == ["c"]
    assert [
        s["id"] for s in repo.list_systems(db, kind="fulfillment", mode="live")
    ] == ["c"]
    assert repo.count_systems(db) == 3
    assert repo.count_systems(db, kind="fulfillment") == 2
    page = repo.list_systems(db, offset=1, limit=1)
    assert [s["id"] for s in page] == ["b"]


def test_list_systems_excludes_soft_deleted() -> None:
    db = _db_with_system("a")
    transaction(
        lambda conn: repo.insert_system(conn, entry=_entry("b"), actor="x"),
        provider=FakeProvider(db),
        sleep=_no_sleep,
    )
    transaction(
        lambda conn: repo.soft_delete_system(conn, system_id="a", actor="x"),
        provider=FakeProvider(db),
        sleep=_no_sleep,
    )
    assert [s["id"] for s in repo.list_systems(db)] == ["b"]
    assert repo.count_systems(db) == 1


# --------------------------------------------------------------------------
# 2. Mapping work functions
# --------------------------------------------------------------------------


def test_insert_mapping_proposed_and_active() -> None:
    db = _db_with_system()
    transaction(
        lambda conn: repo.insert_mapping(
            conn,
            mapping_id="m-proposed",
            system_id="cosmos",
            direction="request",
            status="proposed",
            expression="$a",
            actor="agent",
        ),
        provider=FakeProvider(db),
        sleep=_no_sleep,
    )
    transaction(
        lambda conn: repo.insert_mapping(
            conn,
            mapping_id="m-active",
            system_id="cosmos",
            direction="response",
            status="active",
            expression="$b",
            actor="engineer",
        ),
        provider=FakeProvider(db),
        sleep=_no_sleep,
    )
    proposed = repo.load_mapping(db, "m-proposed", 1)
    active = repo.load_mapping(db, "m-active", 1)
    assert proposed is not None and proposed["status"] == "proposed"
    assert proposed["activated_at"] is None
    assert active is not None and active["status"] == "active"
    assert active["activated_at"] is not None
    assert repo.load_active_mapping(db, "m-proposed") is None
    assert repo.load_active_mapping(db, "m-active") is not None


def test_insert_mapping_version_is_proposed_and_does_not_mutate_active() -> None:
    db = _db_with_system()
    _seed_mapping(db, "m1", versions=1)  # v1 active only
    version = transaction(
        lambda conn: repo.insert_mapping_version(
            conn,
            mapping_id="m1",
            system_id="cosmos",
            direction="request",
            expression="$v2",
            actor="agent",
        ),
        provider=FakeProvider(db),
        sleep=_no_sleep,
    )
    assert version == 2
    v1 = repo.load_mapping(db, "m1", 1)
    v2 = repo.load_mapping(db, "m1", 2)
    assert v1 is not None and v1["status"] == "active"
    assert v2 is not None and v2["status"] == "proposed"
    assert repo.load_active_mapping(db, "m1") == v1


def test_activate_mapping_retires_previous_and_activates_target() -> None:
    db = _db_with_system()
    _seed_mapping(db, "m1", versions=3)
    outcome = transaction(
        lambda conn: repo.activate_mapping(conn, mapping_id="m1", version=2),
        provider=FakeProvider(db),
        sleep=_no_sleep,
    )
    assert outcome == ActivationOutcome.ACTIVATED
    v1 = repo.load_mapping(db, "m1", 1)
    v2 = repo.load_mapping(db, "m1", 2)
    assert v1 is not None and v1["status"] == "retired" and v1["retired_at"] is not None
    assert (
        v2 is not None and v2["status"] == "active" and v2["activated_at"] is not None
    )
    assert repo.load_active_mapping(db, "m1") == v2


def test_activate_mapping_unknown_version_is_not_found() -> None:
    db = _db_with_system()
    _seed_mapping(db, "m1", versions=1)
    outcome = transaction(
        lambda conn: repo.activate_mapping(conn, mapping_id="m1", version=9),
        provider=FakeProvider(db),
        sleep=_no_sleep,
    )
    assert outcome == ActivationOutcome.NOT_FOUND


def test_activate_mapping_non_proposed_is_not_proposed_and_writes_nothing() -> None:
    db = _db_with_system()
    _seed_mapping(db, "m1", versions=2)
    outcome = transaction(
        lambda conn: repo.activate_mapping(conn, mapping_id="m1", version=1),
        provider=FakeProvider(db),
        sleep=_no_sleep,
    )
    assert outcome == ActivationOutcome.NOT_PROPOSED
    # The check runs before any write: the active version is untouched.
    v1 = repo.load_mapping(db, "m1", 1)
    assert v1 is not None and v1["status"] == "active" and v1["retired_at"] is None


def test_retire_mapping_only_from_active() -> None:
    db = _db_with_system()
    _seed_mapping(db, "m1", versions=2)
    assert (
        transaction(
            lambda conn: repo.retire_mapping(conn, mapping_id="m1", version=1),
            provider=FakeProvider(db),
            sleep=_no_sleep,
        )
        is True
    )
    # The proposed version cannot be retired as if active.
    assert (
        transaction(
            lambda conn: repo.retire_mapping(conn, mapping_id="m1", version=2),
            provider=FakeProvider(db),
            sleep=_no_sleep,
        )
        is False
    )


def test_list_mappings_filters_and_counts() -> None:
    db = _db_with_system()
    _seed_mapping(db, "m1", versions=3)
    transaction(
        lambda conn: repo.insert_mapping(
            conn,
            mapping_id="m2",
            system_id="cosmos",
            direction="response",
            status="proposed",
            expression="$x",
            actor="a",
        ),
        provider=FakeProvider(db),
        sleep=_no_sleep,
    )
    assert len(repo.list_mappings(db)) == 4
    assert len(repo.list_mappings(db, system_id="cosmos")) == 4
    assert len(repo.list_mappings(db, status="proposed")) == 3
    assert repo.count_mappings(db) == 4
    assert repo.count_mappings(db, status="active") == 1
    page = repo.list_mappings(db, offset=0, limit=2)
    assert len(page) == 2


# --------------------------------------------------------------------------
# 3. OpenAPI metadata work functions
# --------------------------------------------------------------------------


def test_insert_openapi_assigns_per_system_version() -> None:
    db = _db_with_system()
    v1 = transaction(
        lambda conn: repo.insert_openapi(
            conn,
            system_id="cosmos",
            format="yaml",
            s3_key="openapi/cosmos/1.yaml",
            checksum="sha256:aa",
            size_bytes=100,
            uploaded_by="actor-1",
        ),
        provider=FakeProvider(db),
        sleep=_no_sleep,
    )
    v2 = transaction(
        lambda conn: repo.insert_openapi(
            conn,
            system_id="cosmos",
            format="json",
            s3_key="openapi/cosmos/2.json",
            checksum="sha256:bb",
            size_bytes=200,
            uploaded_by="actor-1",
        ),
        provider=FakeProvider(db),
        sleep=_no_sleep,
    )
    assert (v1, v2) == (1, 2)
    listing = repo.list_openapi_descriptions(db, system_id="cosmos")
    assert [row["version"] for row in listing] == [2, 1]  # newest first
    assert repo.count_openapi_descriptions(db, system_id="cosmos") == 2
    by_id = repo.load_openapi(db, listing[0]["id"])
    assert by_id is not None and by_id["checksum"] == "sha256:bb"
    by_system_version = repo.load_openapi_by_system_version(db, "cosmos", 1)
    assert by_system_version is not None and by_system_version["format"] == "yaml"


# --------------------------------------------------------------------------
# 4. Caller registry + health work functions
# --------------------------------------------------------------------------


def test_load_caller_by_client_id_requires_enabled() -> None:
    db = FakeDSQL()
    db.seed(
        "hub_caller",
        {
            "component": "inventory-sync",
            "client_id": "client-is",
            "mode": "http",
            "callback_url": "https://is.test/callbacks/inventory-sync",
            "receiver_secret_arn": "arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/inventory-sync/callback-hmac",
            "function_arn": None,
            "enabled": True,
            "created_at": datetime.now(UTC),
            "updated_at": datetime.now(UTC),
        },
    )
    db.seed(
        "hub_caller",
        {
            "component": "disabled-one",
            "client_id": "client-off",
            "mode": "http",
            "callback_url": None,
            "receiver_secret_arn": None,
            "function_arn": None,
            "enabled": False,
            "created_at": datetime.now(UTC),
            "updated_at": datetime.now(UTC),
        },
    )
    caller = repo.load_caller_by_client_id(db, "client-is")
    assert caller is not None
    assert caller["component"] == "inventory-sync"
    assert caller["mode"] == "http"
    assert repo.load_caller_by_client_id(db, "client-off") is None
    assert repo.load_caller_by_client_id(db, "client-unknown") is None


def test_list_health_due_respects_interval_and_soft_delete() -> None:
    db = FakeDSQL()
    now = datetime.now(UTC)
    transaction(
        lambda conn: [
            repo.insert_system(conn, entry=_entry("never-checked"), actor="x"),
            repo.insert_system(
                conn,
                entry=_entry(
                    "recent", health={"path": "/health", "intervalMinutes": 60}
                ),
                actor="x",
            ),
            repo.insert_system(
                conn,
                entry=_entry("stale", health={"path": "/health", "intervalMinutes": 5}),
                actor="x",
            ),
        ],
        provider=FakeProvider(db),
        sleep=_no_sleep,
    )
    # Mark 'recent' checked 1 minute ago (interval 60 → not due);
    # 'stale' checked 10 minutes ago (interval 5 → due).
    db.tables["hub_system"][("recent",)]["health_checked_at"] = now - timedelta(
        minutes=1
    )
    db.tables["hub_system"][("stale",)]["health_checked_at"] = now - timedelta(
        minutes=10
    )
    due_ids = {row["id"] for row in repo.list_health_due(db, now=now)}
    assert due_ids == {"never-checked", "stale"}
    # Soft-deleted entries are never due.
    transaction(
        lambda conn: repo.soft_delete_system(
            conn, system_id="never-checked", actor="x"
        ),
        provider=FakeProvider(db),
        sleep=_no_sleep,
    )
    due_ids = {row["id"] for row in repo.list_health_due(db, now=now)}
    assert due_ids == {"stale"}


def test_list_health_due_picks_up_interval_change() -> None:
    """The interval is registry data: an entry checked 10 minutes ago with
    interval 5 is due; after an interval change to 1440 it is not (design §6 —
    the change takes effect on the next tick with no deploy)."""
    db = FakeDSQL()
    now = datetime.now(UTC)
    transaction(
        lambda conn: repo.insert_system(
            conn,
            entry=_entry("s", health={"path": "/health", "intervalMinutes": 5}),
            actor="x",
        ),
        provider=FakeProvider(db),
        sleep=_no_sleep,
    )
    db.tables["hub_system"][("s",)]["health_checked_at"] = now - timedelta(minutes=10)
    assert {row["id"] for row in repo.list_health_due(db, now=now)} == {"s"}
    transaction(
        lambda conn: repo.update_system(
            conn,
            system_id="s",
            fields={"health": {"path": "/health", "intervalMinutes": 1440}},
            actor="x",
        ),
        provider=FakeProvider(db),
        sleep=_no_sleep,
    )
    db.tables["hub_system"][("s",)]["health_checked_at"] = now - timedelta(minutes=10)
    assert repo.list_health_due(db, now=now) == []


def test_update_health_status_single_row() -> None:
    db = _db_with_system()
    checked = datetime.now(UTC)
    ok = transaction(
        lambda conn: repo.update_health_status(
            conn, system_id="cosmos", health_status="healthy", checked_at=checked
        ),
        provider=FakeProvider(db),
        sleep=_no_sleep,
    )
    assert ok is True
    system = repo.load_system(db, "cosmos")
    assert system is not None
    assert system["health_status"] == "healthy"
    assert system["health_checked_at"] is not None
    # An unknown system updates nothing.
    assert (
        transaction(
            lambda conn: repo.update_health_status(
                conn, system_id="ghost", health_status="healthy", checked_at=checked
            ),
            provider=FakeProvider(db),
            sleep=_no_sleep,
        )
        is False
    )


# --------------------------------------------------------------------------
# 5. Parameter binding — values never reach the SQL text (task 2.2 verify)
# --------------------------------------------------------------------------


def test_every_value_is_a_bound_parameter_never_interpolated() -> None:
    """Run every work function with sentinel values and prove: no sentinel
    appears in any executed SQL text, and every statement's placeholder count
    matches its bound params (AGENTS.md §8.4 — parameterized SQL only)."""
    db = FakeDSQL()
    sentinel = "SENTINEL-VALUE-9f3a"
    provider = FakeProvider(db)

    def run(work: Any) -> None:
        transaction(work, provider=provider, sleep=_no_sleep)

    run(
        lambda conn: repo.insert_system(
            conn,
            entry=_entry(sentinel, name=sentinel, base_url=f"https://{sentinel}.test"),
            actor=sentinel,
        )
    )
    run(
        lambda conn: repo.update_system(
            conn, system_id=sentinel, fields={"name": sentinel}, actor=sentinel
        )
    )
    run(lambda conn: repo.soft_delete_system(conn, system_id=sentinel, actor=sentinel))
    run(lambda conn: repo.load_system(conn, sentinel))
    run(lambda conn: repo.list_systems(conn, kind=sentinel, mode=sentinel))
    run(lambda conn: repo.count_systems(conn, kind=sentinel))
    run(lambda conn: repo.list_system_versions(conn, system_id=sentinel))
    run(lambda conn: repo.count_system_versions(conn, system_id=sentinel))
    run(
        lambda conn: repo.insert_mapping(
            conn,
            mapping_id=sentinel,
            system_id=sentinel,
            direction="request",
            status="proposed",
            expression=sentinel,
            actor=sentinel,
            description=sentinel,
        )
    )
    run(
        lambda conn: repo.insert_mapping_version(
            conn,
            mapping_id=sentinel,
            system_id=sentinel,
            direction="request",
            expression=sentinel,
            actor=sentinel,
        )
    )
    run(lambda conn: repo.load_mapping(conn, sentinel, 1))
    run(lambda conn: repo.load_active_mapping(conn, sentinel))
    run(lambda conn: repo.list_mappings(conn, system_id=sentinel, status=sentinel))
    run(lambda conn: repo.count_mappings(conn, system_id=sentinel))
    run(lambda conn: repo.activate_mapping(conn, mapping_id=sentinel, version=1))
    run(lambda conn: repo.retire_mapping(conn, mapping_id=sentinel, version=1))
    run(
        lambda conn: repo.insert_openapi(
            conn,
            system_id=sentinel,
            format="json",
            s3_key=sentinel,
            checksum=sentinel,
            size_bytes=1,
            uploaded_by=sentinel,
        )
    )
    run(lambda conn: repo.load_openapi(conn, sentinel))
    run(lambda conn: repo.load_openapi_by_system_version(conn, sentinel, 1))
    run(lambda conn: repo.list_openapi_descriptions(conn, system_id=sentinel))
    run(lambda conn: repo.count_openapi_descriptions(conn, system_id=sentinel))
    run(lambda conn: repo.load_caller_by_client_id(conn, sentinel))
    run(lambda conn: repo.list_health_due(conn, now=datetime.now(UTC)))
    run(
        lambda conn: repo.update_health_status(
            conn,
            system_id=sentinel,
            health_status=sentinel,
            checked_at=datetime.now(UTC),
        )
    )

    assert db.executed, "no statements were executed"
    for sql, params in db.executed:
        assert sentinel not in sql, f"value interpolated into SQL: {sql!r}"
        placeholders = sql.count("%s")
        bound = len(params) if params else 0
        assert placeholders == bound, (
            f"placeholder/param mismatch ({placeholders} vs {bound}): {sql!r}"
        )


# --------------------------------------------------------------------------
# 6. Activation serialization (task 2.2 verify — the §2.4 concurrency claim)
# --------------------------------------------------------------------------


def test_two_concurrent_activations_serialize_one_wins_loser_rereads() -> None:
    """Two concurrent activations of different proposed versions of the same
    mapping serialize through the OCC retry: the loser's commit conflicts
    (40001), its whole transaction retries, and the retry re-reads the
    winner's committed state before re-evaluating (design §2.4)."""
    db = _db_with_system()
    _seed_mapping(db, "m1", versions=3)  # v1 active, v2+v3 proposed
    provider = FakeProvider(db)
    attempts = {"t2": 0}

    def t1_activate_v2() -> None:
        # The other unit of work, run to completion inside T2's statement.
        transaction(
            lambda conn: repo.activate_mapping(conn, mapping_id="m1", version=2),
            provider=provider,
            sleep=_no_sleep,
        )

    # When T2 issues its retire write, T1 completes first (the interleave).
    db.interleave("retired_at = now()", t1_activate_v2)

    def t2_work(conn: Any) -> ActivationOutcome:
        attempts["t2"] += 1
        return repo.activate_mapping(conn, mapping_id="m1", version=3)

    outcome = transaction(t2_work, provider=provider, sleep=_no_sleep)

    assert outcome == ActivationOutcome.ACTIVATED
    assert attempts["t2"] == 2, "the loser's transaction must retry once"
    assert db.conflicts == 1, "exactly one commit must have conflicted"
    # Final state: the loser's target (v3) is active; v1 (the old active)
    # and v2 (the winner) are both retired — the winner's state survived.
    v1 = repo.load_mapping(db, "m1", 1)
    v2 = repo.load_mapping(db, "m1", 2)
    v3 = repo.load_mapping(db, "m1", 3)
    assert v1 is not None and v1["status"] == "retired"
    assert v2 is not None and v2["status"] == "retired"
    assert v3 is not None and v3["status"] == "active"
    active = repo.load_active_mapping(db, "m1")
    assert active is not None and active["version"] == 3


def test_concurrent_duplicate_system_insert_conflicts_then_violates() -> None:
    """A concurrent insert of the same new id conflicts at commit (retryable
    40001 — the wrapper retries); the retry then sees the now-existing row and
    hits the non-retryable 23505 path (the service maps that to 409
    StateConflict). A duplicate of a pre-existing id is 23505 immediately."""
    db = _db_with_system()
    provider = FakeProvider(db)

    # 1. Duplicate of a pre-existing id → 23505, non-retryable.
    with pytest.raises(UniqueViolationError):
        transaction(
            lambda conn: repo.insert_system(conn, entry=_entry("cosmos"), actor="a"),
            provider=provider,
            sleep=_no_sleep,
        )

    # 2. Concurrent insert of the same NEW id: the interleave commits the
    #    other transaction between this transaction's snapshot and its
    #    commit → 40001 at commit; the retry sees the existing row → 23505.
    def concurrent() -> None:
        transaction(
            lambda conn: repo.insert_system(conn, entry=_entry("other"), actor="b"),
            provider=provider,
            sleep=_no_sleep,
        )

    db.interleave("INSERT INTO hub_system_version", concurrent)
    with pytest.raises(UniqueViolationError):
        transaction(
            lambda conn: repo.insert_system(conn, entry=_entry("other"), actor="a"),
            provider=provider,
            sleep=_no_sleep,
        )
    assert db.conflicts == 1, "the concurrent commit must have conflicted once"


# --------------------------------------------------------------------------
# 7. Fail-closed composition (design §E.1(a)/(b)/(d)) — the list/count
#    queries compose through the validated galaxy_common.db helpers at call
#    time, so a hostile identifier or clause fragment is rejected with
#    ValueError before any SQL text exists.
# --------------------------------------------------------------------------


def test_list_and_count_queries_compose_through_validated_helpers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = FakeDSQL()
    monkeypatch.setattr(repo, "_SYSTEM_COLUMNS", ("id", "id; DROP TABLE hub_system"))
    with pytest.raises(ValueError):
        repo.list_systems(db)
    monkeypatch.undo()

    monkeypatch.setattr(
        repo,
        "_SYSTEM_LIST_CONDITIONS",
        {"kind": "kind = %s; DROP TABLE hub_system"},
    )
    with pytest.raises(ValueError):
        repo.count_systems(db, kind="fulfillment")
    monkeypatch.undo()

    monkeypatch.setattr(repo, "_MAPPING_LIST_CONDITIONS", {"status": "status = %s --"})
    with pytest.raises(ValueError):
        repo.list_mappings(db, status="proposed")
    with pytest.raises(ValueError):
        repo.count_mappings(db, status="proposed")
    monkeypatch.undo()


# --------------------------------------------------------------------------
# 8. Composed-statement goldens (design §E.3) — each migrated statement is
#    byte-identical to the captured pre-migration text (regression pin).
# --------------------------------------------------------------------------

_SYSTEM_COLUMN_LIST = (
    "id, name, description, kind, mode, base_url, auth, callback, timeouts, "
    "retry, rate_limit, operations, health, queue, inbound, health_status, "
    "health_checked_at, current_version, created_at, updated_at, deleted_at"
)
_MAPPING_COLUMN_LIST = (
    "id, version, system_id, direction, status, expression, description, "
    "created_by, created_at, activated_at, retired_at"
)
_OPENAPI_COLUMN_LIST = (
    "id, system_id, version, format, s3_key, checksum, size_bytes, "
    "uploaded_by, created_at"
)
_NOTIFICATION_COLUMN_LIST = (
    "id, system_id, external_ref, notification_id, outcome, event_type, "
    "event_id, payload_hash, correlation_id, received_at"
)
_OUTBOX_COLUMN_LIST = "id, aggregate_id, event_type, payload, created_at, published_at"


def test_composed_statement_constants_are_byte_identical() -> None:
    assert repo._SELECT_SYSTEM_BY_ID == (
        f"SELECT {_SYSTEM_COLUMN_LIST} FROM hub_system "
        "WHERE id = %s AND deleted_at IS NULL"
    )
    assert repo._SELECT_SYSTEM_ANY_BY_ID == (
        f"SELECT {_SYSTEM_COLUMN_LIST} FROM hub_system WHERE id = %s"
    )
    assert repo._SELECT_SYSTEM_VERSIONS == (
        "SELECT system_id, version, action, snapshot, changed_fields, actor, "
        "created_at FROM hub_system_version WHERE system_id = %s "
        "ORDER BY version DESC LIMIT %s OFFSET %s"
    )
    assert repo._SELECT_MAPPING_BY_ID_VERSION == (
        f"SELECT {_MAPPING_COLUMN_LIST} FROM hub_mapping WHERE id = %s AND version = %s"
    )
    assert repo._SELECT_ACTIVE_MAPPING == (
        f"SELECT {_MAPPING_COLUMN_LIST} FROM hub_mapping WHERE id = %s AND status = %s"
    )
    assert repo._SELECT_OPENAPI_BY_ID == (
        f"SELECT {_OPENAPI_COLUMN_LIST} FROM hub_openapi WHERE id = %s"
    )
    assert repo._SELECT_OPENAPI_BY_SYSTEM_VERSION == (
        f"SELECT {_OPENAPI_COLUMN_LIST} FROM hub_openapi "
        "WHERE system_id = %s AND version = %s"
    )
    assert repo._SELECT_OPENAPI_LIST == (
        f"SELECT {_OPENAPI_COLUMN_LIST} FROM hub_openapi "
        "WHERE system_id = %s ORDER BY version DESC LIMIT %s OFFSET %s"
    )
    assert repo._SELECT_HEALTH_DUE == (
        f"SELECT {_SYSTEM_COLUMN_LIST} FROM hub_system "
        "WHERE deleted_at IS NULL AND (health_checked_at IS NULL OR "
        "health_checked_at + make_interval(mins => "
        "(health ->> 'intervalMinutes')::int) <= %s)"
    )
    assert repo._SELECT_NOTIFICATION_BY_TRIPLE == (
        f"SELECT {_NOTIFICATION_COLUMN_LIST} FROM hub_notification "
        "WHERE system_id = %s AND external_ref = %s AND notification_id = %s"
    )
    assert repo._SELECT_OUTBOX_BY_ID == (
        f"SELECT {_OUTBOX_COLUMN_LIST} FROM hub_outbox WHERE id = %s"
    )


def test_paging_queries_are_byte_identical_to_the_captured_goldens() -> None:
    db = FakeDSQL()

    repo.list_systems(db)
    assert db.executed[-1][0] == (
        f"SELECT {_SYSTEM_COLUMN_LIST} FROM hub_system "
        "WHERE deleted_at IS NULL ORDER BY id LIMIT %s OFFSET %s"
    )
    repo.list_systems(db, kind="fulfillment", mode="live")
    assert db.executed[-1][0] == (
        f"SELECT {_SYSTEM_COLUMN_LIST} FROM hub_system "
        "WHERE deleted_at IS NULL AND kind = %s AND mode = %s "
        "ORDER BY id LIMIT %s OFFSET %s"
    )
    repo.count_systems(db)
    assert db.executed[-1][0] == (
        "SELECT COUNT(*) FROM hub_system WHERE deleted_at IS NULL"
    )
    repo.count_systems(db, kind="fulfillment")
    assert db.executed[-1][0] == (
        "SELECT COUNT(*) FROM hub_system WHERE deleted_at IS NULL AND kind = %s"
    )
    repo.list_mappings(db)
    assert db.executed[-1][0] == (
        f"SELECT {_MAPPING_COLUMN_LIST} FROM hub_mapping "
        "ORDER BY id, version LIMIT %s OFFSET %s"
    )
    repo.list_mappings(
        db,
        system_id="cosmos",
        status="proposed",
        mapping_id="m1",
        direction="request",
    )
    assert db.executed[-1][0] == (
        f"SELECT {_MAPPING_COLUMN_LIST} FROM hub_mapping WHERE "
        "system_id = %s AND status = %s AND id = %s AND direction = %s "
        "ORDER BY id, version LIMIT %s OFFSET %s"
    )
    repo.count_mappings(db)
    assert db.executed[-1][0] == "SELECT COUNT(*) FROM hub_mapping"
    repo.count_mappings(db, status="active")
    assert db.executed[-1][0] == ("SELECT COUNT(*) FROM hub_mapping WHERE status = %s")
