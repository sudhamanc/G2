"""Self-tests for the service-catalog registry test doubles (task 5.1).

Proves the three extended/new test doubles behave like the DSQL subset they
stand in for: read-your-write round-trips over the fixed ``registry_repository``
SQL vocabulary, jsonb decoding for ``applicable_modifiers`` / ``condition`` /
``allowed_values``, the ``23505`` duplicate-code constraint, the shared
``service_catalog_registry_guard`` upsert with transactional rollback, and the
local guard/referrer queries. Test-only, no AWS.
"""

from __future__ import annotations

import uuid
from typing import Any

import psycopg.errors
import pytest
from galaxy_common import db
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from memstore import MemStore, install
from sc_fakedb import FakeDSQL
from sc_registry_fakedb import RegistryDSQL, RegistryProvider
from service_catalog_fakedb import ScriptedDB

from service_catalog import registry_repository as reg

ARCH = "11111111-1111-1111-1111-111111111111"
OTHER_ARCH = "22222222-2222-2222-2222-222222222222"
PATTERN = "33333333-3333-3333-3333-333333333333"
VARIANT_PATTERN = "44444444-4444-4444-4444-444444444444"
VARIANT_ID = "55555555-5555-5555-5555-555555555555"
MODIFIER = "66666666-6666-6666-6666-666666666666"
OTHER_MODIFIER = "77777777-7777-7777-7777-777777777777"


def _insert_archetype(
    conn: Any,
    *,
    archetype_id: str = ARCH,
    code: str = "ship-and-bill",
    pattern_id: str = PATTERN,
    applicable_modifiers: list[str] | None = None,
    variants: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return reg.insert_archetype(
        conn,
        archetype_id=archetype_id,
        code=code,
        name="Ship & Bill",
        description="desc",
        pattern_id=pattern_id,
        ponr_milestone="Delivery confirmed",
        applicable_modifiers=(
            applicable_modifiers if applicable_modifiers is not None else ["install"]
        ),
        created_by="sub-1",
        variants=variants or [],
    )


def _insert_modifier(
    conn: Any,
    *,
    modifier_id: str = MODIFIER,
    code: str = "install",
    value_type: str = "enumerated",
    minimum: int | None = None,
    maximum: int | None = None,
    allowed_values: list[str] | None = None,
) -> dict[str, Any]:
    return reg.insert_modifier(
        conn,
        modifier_id=modifier_id,
        code=code,
        name="Install",
        description=None,
        effect="Toggles tech dispatch",
        value_type=value_type,
        minimum=minimum,
        maximum=maximum,
        allowed_values=allowed_values if allowed_values is not None else [],
        created_by="sub-1",
    )


# -- sc_registry_fakedb: archetypes and variants ----------------------------------


def test_registry_fakedb_archetype_round_trip_parses_jsonb_and_attaches_variants() -> (
    None
):
    fake = RegistryDSQL()
    created = _insert_archetype(
        fake,
        applicable_modifiers=["billingModel", "install"],
        variants=[
            {
                "pattern_id": VARIANT_PATTERN,
                "ponr_milestone_override": "Construction complete",
                "condition": [{"modifier": "buildRequired", "value": "yes"}],
            }
        ],
    )
    assert created["id"] == ARCH
    assert created["status"] == "active"
    assert created["applicable_modifiers"] == ["billingModel", "install"]
    assert created["variants"][0]["archetype_id"] == ARCH
    assert created["variants"][0]["position"] == 0
    assert created["variants"][0]["pattern_id"] == VARIANT_PATTERN
    assert created["variants"][0]["ponr_milestone_override"] == "Construction complete"
    assert created["variants"][0]["condition"] == [
        {"modifier": "buildRequired", "value": "yes"}
    ]

    assert reg.load_archetype(fake, ARCH) == created
    assert reg.load_archetype_by_code(fake, "ship-and-bill") == created
    assert reg.load_archetype(fake, "missing") is None

    total, items = reg.list_archetypes(
        fake, status="active", code="ship-and-bill", offset=0, limit=10
    )
    assert total == 1
    assert [item["id"] for item in items] == [ARCH]
    assert items[0]["variants"] == created["variants"]

    empty_total, empty_items = reg.list_archetypes(
        fake, status="retired", offset=0, limit=10
    )
    assert empty_total == 0 and empty_items == []


def test_registry_fakedb_archetype_update_replaces_variants_and_retires_guarded() -> (
    None
):
    fake = RegistryDSQL()
    _insert_archetype(
        fake,
        applicable_modifiers=["install"],
        variants=[
            {"pattern_id": VARIANT_PATTERN, "condition": []},
            {"pattern_id": PATTERN, "condition": []},
        ],
    )
    reg.update_archetype_content(
        fake,
        ARCH,
        name="Ship and Bill",
        description=None,
        pattern_id=PATTERN,
        ponr_milestone="Delivery confirmed",
        applicable_modifiers=["install", "billingModel"],
    )
    reg.replace_archetype_variants(
        fake,
        ARCH,
        [
            {
                "pattern_id": VARIANT_PATTERN,
                "ponr_milestone_override": "Construction complete",
                "condition": [{"modifier": "install", "value": "pro"}],
            }
        ],
    )
    loaded = reg.load_archetype(fake, ARCH)
    assert loaded is not None
    assert loaded["name"] == "Ship and Bill"
    assert loaded["applicable_modifiers"] == ["install", "billingModel"]
    assert len(loaded["variants"]) == 1
    assert loaded["variants"][0]["condition"] == [
        {"modifier": "install", "value": "pro"}
    ]

    assert reg.retire_archetype(fake, ARCH) == 1
    assert reg.load_archetype(fake, ARCH)["status"] == "retired"  # type: ignore[index]
    assert reg.retire_archetype(fake, ARCH) == 0


def test_registry_fakedb_duplicate_archetype_code_raises_unique_violation_23505() -> (
    None
):
    fake = RegistryDSQL()
    _insert_archetype(fake, archetype_id=ARCH, code="ship-and-bill")
    with pytest.raises(TmfApiError) as ei:
        _insert_archetype(
            fake,
            archetype_id=OTHER_ARCH,
            code="ship-and-bill",
            variants=[{"pattern_id": VARIANT_PATTERN, "condition": []}],
        )
    assert ei.value.kind is TmfErrorKind.STATE_CONFLICT
    assert ei.value.reason == "StateConflict"
    assert "ship-and-bill" in (ei.value.message or "")
    cause = ei.value.__cause__
    assert isinstance(cause, psycopg.errors.UniqueViolation)
    assert cause.sqlstate == "23505"
    assert len(fake.archetypes) == 1
    assert fake.variants == []

    # The fake raises the psycopg error itself when the statement executes.
    raw = RegistryDSQL()
    _insert_archetype(raw, archetype_id=ARCH, code="ship-and-bill")
    with pytest.raises(psycopg.errors.UniqueViolation) as raw_ei:
        raw.execute(
            "INSERT INTO service_catalog_archetype "
            "(id, code, name, description, pattern_id, ponr_milestone, "
            "applicable_modifiers, created_by, status) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, 'active')",
            (
                OTHER_ARCH,
                "ship-and-bill",
                "Ship & Bill",
                None,
                PATTERN,
                "Delivery confirmed",
                "[]",
                "sub-1",
            ),
        )
    assert raw_ei.value.sqlstate == "23505"


# -- sc_registry_fakedb: modifiers ------------------------------------------------


def test_registry_fakedb_modifier_round_trip_parses_domains_and_bounds() -> None:
    fake = RegistryDSQL()
    enumerated = _insert_modifier(
        fake,
        modifier_id=MODIFIER,
        code="install",
        allowed_values=["self", "pro"],
    )
    assert enumerated["id"] == MODIFIER
    assert enumerated["status"] == "active"
    assert enumerated["value_type"] == "enumerated"
    assert enumerated["allowed_values"] == ["self", "pro"]
    assert enumerated["minimum"] is None and enumerated["maximum"] is None

    assert reg.load_modifier(fake, MODIFIER) == enumerated
    assert reg.load_modifier_by_code(fake, "install") == enumerated
    assert reg.load_modifier(fake, "missing") is None

    total, items = reg.list_modifiers(
        fake, status="active", code="install", offset=0, limit=10
    )
    assert total == 1 and [item["id"] for item in items] == [MODIFIER]
    assert reg.list_modifiers(fake, status="retired", offset=0, limit=10) == (0, [])

    integer = _insert_modifier(
        fake,
        modifier_id=OTHER_MODIFIER,
        code="quantitySeat",
        value_type="integer",
        minimum=1,
        maximum=10000,
        allowed_values=[],
    )
    assert integer["minimum"] == 1 and integer["maximum"] == 10000
    assert integer["allowed_values"] == []

    reg.update_modifier_content(
        fake,
        MODIFIER,
        name="Install v2",
        description=None,
        effect="Toggles tech dispatch",
        minimum=None,
        maximum=None,
        allowed_values=["self"],
    )
    updated = reg.load_modifier(fake, MODIFIER)
    assert updated is not None
    assert updated["name"] == "Install v2"
    assert updated["allowed_values"] == ["self"]

    assert reg.retire_modifier(fake, MODIFIER) == 1
    assert reg.load_modifier(fake, MODIFIER)["status"] == "retired"  # type: ignore[index]
    assert reg.retire_modifier(fake, MODIFIER) == 0


def test_registry_fakedb_duplicate_modifier_code_raises_unique_violation_23505() -> (
    None
):
    fake = RegistryDSQL()
    _insert_modifier(fake, modifier_id=MODIFIER, code="install")
    with pytest.raises(TmfApiError) as ei:
        _insert_modifier(fake, modifier_id=OTHER_MODIFIER, code="install")
    assert ei.value.kind is TmfErrorKind.STATE_CONFLICT
    assert ei.value.reason == "StateConflict"
    assert "install" in (ei.value.message or "")
    cause = ei.value.__cause__
    assert isinstance(cause, psycopg.errors.UniqueViolation)
    assert cause.sqlstate == "23505"
    assert len(fake.modifiers) == 1


# -- sc_registry_fakedb: guard row and transactions --------------------------------


def test_registry_fakedb_guard_upsert_increments_and_rolls_back() -> None:
    fake = RegistryDSQL()
    reg.upsert_registry_guard(fake, reg.REGISTRY_GUARD_KEY)
    assert fake.guard == {reg.REGISTRY_GUARD_KEY: 1}
    reg.upsert_registry_guard(fake, reg.REGISTRY_GUARD_KEY)
    assert fake.guard == {reg.REGISTRY_GUARD_KEY: 2}

    def failing(conn: Any) -> None:
        reg.upsert_registry_guard(conn, reg.REGISTRY_GUARD_KEY)
        raise TmfApiError(TmfErrorKind.STATE_CONFLICT, reason="StateConflict")

    with pytest.raises(TmfApiError):
        db.transaction(failing, provider=RegistryProvider(fake), sleep=lambda _: None)
    assert fake.guard == {reg.REGISTRY_GUARD_KEY: 2}

    def succeeding(conn: Any) -> None:
        reg.upsert_registry_guard(conn, reg.REGISTRY_GUARD_KEY)

    db.transaction(succeeding, provider=RegistryProvider(fake), sleep=lambda _: None)
    assert fake.guard == {reg.REGISTRY_GUARD_KEY: 3}


def test_registry_fakedb_transaction_rollback_discards_registry_inserts() -> None:
    fake = RegistryDSQL()
    _insert_archetype(fake, archetype_id=ARCH, code="ship-and-bill")
    _insert_modifier(fake, modifier_id=MODIFIER, code="install")

    def failing(conn: Any) -> None:
        _insert_archetype(
            conn,
            archetype_id=OTHER_ARCH,
            code="pure-service",
            variants=[{"pattern_id": VARIANT_PATTERN, "condition": []}],
        )
        _insert_modifier(conn, modifier_id=OTHER_MODIFIER, code="quantitySeat")
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")

    with pytest.raises(TmfApiError):
        db.transaction(failing, provider=RegistryProvider(fake), sleep=lambda _: None)
    assert [a["id"] for a in fake.archetypes] == [ARCH]
    assert all(v["archetype_id"] == ARCH for v in fake.variants)
    assert [m["id"] for m in fake.modifiers] == [MODIFIER]


# -- sc_registry_fakedb: local guard / referrer queries ---------------------------


def test_registry_fakedb_guard_queries_join_variants_and_active_archetypes() -> None:
    fake = RegistryDSQL()
    _insert_archetype(
        fake,
        archetype_id=ARCH,
        code="managed-hardware-service",
        pattern_id=PATTERN,
        applicable_modifiers=["install", "billingModel"],
        variants=[
            {
                "pattern_id": VARIANT_PATTERN,
                "condition": [{"modifier": "install", "value": "pro"}],
            }
        ],
    )
    _insert_archetype(
        fake,
        archetype_id=OTHER_ARCH,
        code="old-service",
        pattern_id=PATTERN,
        applicable_modifiers=["install"],
    )
    assert reg.retire_archetype(fake, OTHER_ARCH) == 1

    assert reg.archetype_referrer_for_pattern(fake, PATTERN) == {
        "id": ARCH,
        "code": "managed-hardware-service",
        "status": "active",
        "reference": "base",
    }
    assert reg.archetype_referrer_for_pattern(fake, VARIANT_PATTERN) == {
        "id": ARCH,
        "code": "managed-hardware-service",
        "status": "active",
        "reference": "variant",
    }
    assert reg.archetype_referrer_for_pattern(fake, str(uuid.uuid4())) is None

    assert reg.active_archetype_pattern_refs(fake) == [
        {
            "archetype_id": ARCH,
            "code": "managed-hardware-service",
            "pattern_id": PATTERN,
            "reference": "base",
        },
        {
            "archetype_id": ARCH,
            "code": "managed-hardware-service",
            "pattern_id": VARIANT_PATTERN,
            "reference": "variant",
        },
    ]
    assert reg.active_archetype_pattern_refs(fake, exclude_archetype_id=ARCH) == []

    assert reg.active_archetypes_applying_modifier(fake, "install") == [
        {"id": ARCH, "code": "managed-hardware-service"}
    ]
    assert reg.active_archetypes_applying_modifier(fake, "delivery") == []
    assert reg.active_archetype_conditions_for_modifier(fake, "install") == [
        {
            "archetype_id": ARCH,
            "code": "managed-hardware-service",
            "modifier": "install",
            "value": "pro",
        }
    ]


# -- sc_registry_fakedb: outbox and audit rows (handler-test support) -------------


def test_registry_fakedb_accepts_outbox_and_audit_inserts() -> None:
    from galaxy_common.events import EventSpec, OutboxWriter
    from galaxy_common.outbox import mark_outbox_published

    from service_catalog import audit

    fake = RegistryDSQL()
    spec = EventSpec(
        component="service-catalog",
        event_type="ArchetypeStateChangeEvent",
        subject=ARCH,
        event={"archetype": {"id": ARCH, "code": "ship-and-bill", "status": "active"}},
        order_id=None,
    )
    row = OutboxWriter(table="service_catalog_outbox").write(
        fake, spec, correlation_id="corr-1"
    )
    assert len(fake.outbox) == 1
    assert fake.outbox[0]["id"] == row.id
    assert fake.outbox[0]["event_type"] == "ArchetypeStateChangeEvent"
    assert fake.outbox[0]["payload"]["id"] == row.id
    assert fake.outbox[0]["payload"]["subject"] == ARCH
    mark_outbox_published(fake, row.id, "service_catalog_outbox")
    assert fake.outbox[0]["published_at"] is not None

    audit.write(
        fake,
        entity_type="archetype",
        entity_id=ARCH,
        action="created",
        actor=("sub-1", "human"),
        correlation_id="corr-1",
        environment="dev",
        new_values={"code": "ship-and-bill"},
    )
    assert len(fake.audit_records) == 1
    record = fake.audit_records[0]
    assert record["entity_type"] == "archetype"
    assert record["entity_id"] == ARCH
    assert record["action"] == "created"
    assert record["environment"] == "dev"
    assert record["new_values"] == {"code": "ship-and-bill"}


# -- sc_fakedb.FakeDSQL: registry tables in its SQL vocabulary --------------------


def test_sc_fakedb_registry_round_trip_encodes_jsonb_and_guard_row() -> None:
    dsql = FakeDSQL()
    reg.upsert_registry_guard(dsql, reg.REGISTRY_GUARD_KEY)
    guards = dsql.tables["service_catalog_registry_guard"]
    assert len(guards) == 1
    assert guards[0]["guard_key"] == reg.REGISTRY_GUARD_KEY
    assert guards[0]["row_version"] == 1
    reg.upsert_registry_guard(dsql, reg.REGISTRY_GUARD_KEY)
    assert len(guards) == 1
    assert guards[0]["row_version"] == 2

    created = _insert_archetype(
        dsql,
        applicable_modifiers=["install", "billingModel"],
        variants=[
            {
                "pattern_id": VARIANT_PATTERN,
                "ponr_milestone_override": "Construction complete",
                "condition": [{"modifier": "install", "value": "pro"}],
            }
        ],
    )
    assert created["applicable_modifiers"] == ["install", "billingModel"]
    assert created["variants"][0]["condition"] == [
        {"modifier": "install", "value": "pro"}
    ]
    loaded = reg.load_archetype_by_code(dsql, "ship-and-bill")
    assert loaded == created

    total, items = reg.list_archetypes(
        dsql, status="active", code="ship-and-bill", offset=0, limit=10
    )
    assert total == 1
    assert [item["id"] for item in items] == [ARCH]
    assert items[0]["variants"] == created["variants"]

    reg.update_archetype_content(
        dsql,
        ARCH,
        name="Ship and Bill",
        description="edited",
        pattern_id=PATTERN,
        ponr_milestone="Delivery confirmed",
        applicable_modifiers=["billingModel"],
    )
    reg.replace_archetype_variants(
        dsql,
        ARCH,
        [
            {
                "pattern_id": VARIANT_PATTERN,
                "ponr_milestone_override": None,
                "condition": [],
            }
        ],
    )
    edited = reg.load_archetype(dsql, ARCH)
    assert edited is not None
    assert edited["name"] == "Ship and Bill"
    assert edited["description"] == "edited"
    assert edited["applicable_modifiers"] == ["billingModel"]
    assert len(edited["variants"]) == 1
    assert edited["variants"][0]["condition"] == []

    assert reg.retire_archetype(dsql, ARCH) == 1
    retired = reg.load_archetype(dsql, ARCH)
    assert retired is not None and retired["status"] == "retired"
    assert reg.retire_archetype(dsql, ARCH) == 0


def test_sc_fakedb_registry_modifier_round_trip_encodes_jsonb_and_bounds() -> None:
    dsql = FakeDSQL()
    enumerated = _insert_modifier(
        dsql,
        modifier_id=MODIFIER,
        code="install",
        allowed_values=["self", "pro"],
    )
    assert enumerated["allowed_values"] == ["self", "pro"]
    assert enumerated["minimum"] is None and enumerated["maximum"] is None
    assert reg.load_modifier(dsql, MODIFIER) == enumerated
    assert reg.load_modifier_by_code(dsql, "install") == enumerated

    integer = _insert_modifier(
        dsql,
        modifier_id=OTHER_MODIFIER,
        code="quantitySeat",
        value_type="integer",
        minimum=1,
        maximum=10000,
    )
    assert integer["minimum"] == 1 and integer["maximum"] == 10000
    assert integer["allowed_values"] == []

    total, items = reg.list_modifiers(dsql, status="active", offset=0, limit=10)
    assert total == 2
    assert [item["code"] for item in items] == ["install", "quantitySeat"]

    reg.update_modifier_content(
        dsql,
        MODIFIER,
        name="Install v2",
        description=None,
        effect="Toggles tech dispatch",
        minimum=None,
        maximum=None,
        allowed_values=["self"],
    )
    updated = reg.load_modifier(dsql, MODIFIER)
    assert updated is not None
    assert updated["name"] == "Install v2"
    assert updated["allowed_values"] == ["self"]
    assert updated["value_type"] == "enumerated"

    assert reg.retire_modifier(dsql, MODIFIER) == 1
    assert reg.retire_modifier(dsql, MODIFIER) == 0
    retired = reg.load_modifier(dsql, MODIFIER)
    assert retired is not None and retired["status"] == "retired"
    assert reg.list_modifiers(dsql, status="retired", offset=0, limit=10)[0] == 1


def test_sc_fakedb_registry_guard_queries_join_and_rollback() -> None:
    dsql = FakeDSQL()
    _insert_archetype(
        dsql,
        archetype_id=ARCH,
        code="managed-hardware-service",
        applicable_modifiers=["install", "billingModel"],
        variants=[
            {
                "pattern_id": VARIANT_PATTERN,
                "condition": [{"modifier": "install", "value": "pro"}],
            }
        ],
    )
    _insert_archetype(
        dsql,
        archetype_id=OTHER_ARCH,
        code="old-service",
        applicable_modifiers=["install"],
    )
    assert reg.retire_archetype(dsql, OTHER_ARCH) == 1

    assert reg.archetype_referrer_for_pattern(dsql, PATTERN) == {
        "id": ARCH,
        "code": "managed-hardware-service",
        "status": "active",
        "reference": "base",
    }
    assert reg.archetype_referrer_for_pattern(dsql, VARIANT_PATTERN) == {
        "id": ARCH,
        "code": "managed-hardware-service",
        "status": "active",
        "reference": "variant",
    }
    assert reg.archetype_referrer_for_pattern(dsql, str(uuid.uuid4())) is None

    assert reg.active_archetype_pattern_refs(dsql) == [
        {
            "archetype_id": ARCH,
            "code": "managed-hardware-service",
            "pattern_id": PATTERN,
            "reference": "base",
        },
        {
            "archetype_id": ARCH,
            "code": "managed-hardware-service",
            "pattern_id": VARIANT_PATTERN,
            "reference": "variant",
        },
    ]
    assert reg.active_archetypes_applying_modifier(dsql, "install") == [
        {"id": ARCH, "code": "managed-hardware-service"}
    ]
    assert reg.active_archetype_conditions_for_modifier(dsql, "install") == [
        {
            "archetype_id": ARCH,
            "code": "managed-hardware-service",
            "modifier": "install",
            "value": "pro",
        }
    ]

    def failing(conn: Any) -> None:
        reg.upsert_registry_guard(conn, reg.REGISTRY_GUARD_KEY)
        _insert_modifier(conn, modifier_id=MODIFIER, code="install")
        reg.replace_archetype_variants(conn, ARCH, [])
        raise TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput")

    with pytest.raises(TmfApiError):
        db.transaction(failing, provider=_FakeProvider(dsql), sleep=lambda _: None)
    assert dsql.tables.get("service_catalog_registry_guard", []) == []
    assert dsql.tables.get("service_catalog_modifier", []) == []
    after = reg.load_archetype(dsql, ARCH)
    assert after is not None and len(after["variants"]) == 1
    assert after["variants"][0]["condition"] == [
        {"modifier": "install", "value": "pro"}
    ]


class _FakeProvider:
    """ConnectionProvider returning one fixed :class:`FakeDSQL`."""

    def __init__(self, conn: FakeDSQL) -> None:
        self.conn = conn

    def connect(self) -> FakeDSQL:
        return self.conn

    def invalidate(self, conn: Any) -> None:
        pass


# -- memstore.MemStore: registry store, guard upsert, pattern referrer ------------


def test_memstore_registry_archetype_and_modifier_round_trip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = MemStore()
    install(monkeypatch, store)
    conn = ScriptedDB()
    created = _insert_archetype(
        conn,
        applicable_modifiers=["billingModel", "install"],
        variants=[
            {
                "pattern_id": VARIANT_PATTERN,
                "ponr_milestone_override": "Construction complete",
                "condition": [{"modifier": "buildRequired", "value": "yes"}],
            }
        ],
    )
    assert created["status"] == "active"
    assert created["applicable_modifiers"] == ["billingModel", "install"]
    assert created["variants"][0]["condition"] == [
        {"modifier": "buildRequired", "value": "yes"}
    ]
    assert reg.load_archetype(conn, ARCH) == created
    assert reg.load_archetype_by_code(conn, "ship-and-bill") == created
    assert reg.load_archetype(conn, "missing") is None

    total, items = reg.list_archetypes(
        conn, status="active", code="ship-and-bill", offset=0, limit=10
    )
    assert total == 1 and [item["id"] for item in items] == [ARCH]
    assert items[0]["variants"] == created["variants"]

    reg.update_archetype_content(
        conn,
        ARCH,
        name="Ship and Bill",
        description="edited",
        pattern_id=PATTERN,
        ponr_milestone="Delivery confirmed",
        applicable_modifiers=["install"],
    )
    reg.replace_archetype_variants(
        conn,
        ARCH,
        [
            {
                "pattern_id": VARIANT_PATTERN,
                "ponr_milestone_override": None,
                "condition": [],
            }
        ],
    )
    loaded = reg.load_archetype(conn, ARCH)
    assert loaded is not None
    assert loaded["name"] == "Ship and Bill"
    assert loaded["description"] == "edited"
    assert loaded["applicable_modifiers"] == ["install"]
    assert len(loaded["variants"]) == 1 and loaded["variants"][0]["condition"] == []

    assert reg.retire_archetype(conn, ARCH) == 1
    retired = reg.load_archetype(conn, ARCH)
    assert retired is not None and retired["status"] == "retired"
    assert reg.retire_archetype(conn, ARCH) == 0

    enumerated = _insert_modifier(
        conn, modifier_id=MODIFIER, code="install", allowed_values=["self", "pro"]
    )
    assert enumerated["allowed_values"] == ["self", "pro"]
    assert enumerated["minimum"] is None and enumerated["maximum"] is None
    assert reg.load_modifier(conn, MODIFIER) == enumerated
    assert reg.load_modifier_by_code(conn, "install") == enumerated

    integer = _insert_modifier(
        conn,
        modifier_id=OTHER_MODIFIER,
        code="quantitySeat",
        value_type="integer",
        minimum=1,
        maximum=10000,
    )
    assert integer["minimum"] == 1 and integer["maximum"] == 10000
    assert integer["allowed_values"] == []
    total, items = reg.list_modifiers(conn, status="active", offset=0, limit=10)
    assert total == 2 and [item["id"] for item in items] == [MODIFIER, OTHER_MODIFIER]

    reg.update_modifier_content(
        conn,
        MODIFIER,
        name="Install v2",
        description=None,
        effect="Toggles tech dispatch",
        minimum=None,
        maximum=None,
        allowed_values=["self"],
    )
    updated = reg.load_modifier(conn, MODIFIER)
    assert updated is not None
    assert updated["name"] == "Install v2"
    assert updated["allowed_values"] == ["self"]
    assert reg.retire_modifier(conn, MODIFIER) == 1
    assert reg.retire_modifier(conn, MODIFIER) == 0


def test_memstore_registry_duplicate_code_raises_state_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = MemStore()
    install(monkeypatch, store)
    conn = ScriptedDB()
    _insert_archetype(conn, archetype_id=ARCH, code="pure-service")
    with pytest.raises(TmfApiError) as ei:
        _insert_archetype(conn, archetype_id=OTHER_ARCH, code="pure-service")
    assert ei.value.kind is TmfErrorKind.STATE_CONFLICT
    assert ei.value.reason == "StateConflict"
    assert "pure-service" in (ei.value.message or "")
    assert list(store.archetypes) == [ARCH]

    _insert_modifier(conn, modifier_id=MODIFIER, code="install")
    with pytest.raises(TmfApiError) as ei2:
        _insert_modifier(conn, modifier_id=OTHER_MODIFIER, code="install")
    assert ei2.value.kind is TmfErrorKind.STATE_CONFLICT
    assert ei2.value.reason == "StateConflict"
    assert "install" in (ei2.value.message or "")
    assert list(store.modifiers) == [MODIFIER]


def test_memstore_registry_guard_upsert_and_pattern_referrer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = MemStore()
    install(monkeypatch, store)
    conn = ScriptedDB()
    reg.upsert_registry_guard(conn, reg.REGISTRY_GUARD_KEY)
    assert store.registry_guard == {reg.REGISTRY_GUARD_KEY: 1}
    reg.upsert_registry_guard(conn, reg.REGISTRY_GUARD_KEY)
    assert store.registry_guard == {reg.REGISTRY_GUARD_KEY: 2}

    _insert_archetype(
        conn,
        archetype_id=ARCH,
        code="managed-hardware-service",
        pattern_id=PATTERN,
        applicable_modifiers=["install", "billingModel"],
        variants=[
            {
                "pattern_id": VARIANT_PATTERN,
                "condition": [{"modifier": "install", "value": "pro"}],
            }
        ],
    )
    _insert_archetype(
        conn,
        archetype_id=OTHER_ARCH,
        code="old-service",
        pattern_id=PATTERN,
        applicable_modifiers=["install"],
    )

    assert reg.archetype_referrer_for_pattern(conn, PATTERN) == {
        "id": ARCH,
        "code": "managed-hardware-service",
        "status": "active",
        "reference": "base",
    }
    assert reg.archetype_referrer_for_pattern(conn, VARIANT_PATTERN) == {
        "id": ARCH,
        "code": "managed-hardware-service",
        "status": "active",
        "reference": "variant",
    }
    assert reg.archetype_referrer_for_pattern(conn, str(uuid.uuid4())) is None

    assert reg.active_archetype_pattern_refs(conn) == [
        {
            "archetype_id": ARCH,
            "code": "managed-hardware-service",
            "pattern_id": PATTERN,
            "reference": "base",
        },
        {
            "archetype_id": OTHER_ARCH,
            "code": "old-service",
            "pattern_id": PATTERN,
            "reference": "base",
        },
        {
            "archetype_id": ARCH,
            "code": "managed-hardware-service",
            "pattern_id": VARIANT_PATTERN,
            "reference": "variant",
        },
    ]
    assert reg.active_archetype_pattern_refs(conn, exclude_archetype_id=ARCH) == [
        {
            "archetype_id": OTHER_ARCH,
            "code": "old-service",
            "pattern_id": PATTERN,
            "reference": "base",
        }
    ]
    assert reg.active_archetypes_applying_modifier(conn, "install") == [
        {"id": ARCH, "code": "managed-hardware-service"},
        {"id": OTHER_ARCH, "code": "old-service"},
    ]
    assert reg.active_archetype_conditions_for_modifier(conn, "install") == [
        {
            "archetype_id": ARCH,
            "code": "managed-hardware-service",
            "modifier": "install",
            "value": "pro",
        }
    ]

    assert reg.retire_archetype(conn, ARCH) == 1
    assert reg.archetype_referrer_for_pattern(conn, PATTERN) == {
        "id": ARCH,
        "code": "managed-hardware-service",
        "status": "retired",
        "reference": "base",
    }
    assert reg.archetype_referrer_for_pattern(conn, VARIANT_PATTERN) == {
        "id": ARCH,
        "code": "managed-hardware-service",
        "status": "retired",
        "reference": "variant",
    }
    assert reg.active_archetype_pattern_refs(conn) == [
        {
            "archetype_id": OTHER_ARCH,
            "code": "old-service",
            "pattern_id": PATTERN,
            "reference": "base",
        }
    ]
    assert reg.active_archetypes_applying_modifier(conn, "install") == [
        {"id": OTHER_ARCH, "code": "old-service"}
    ]
    assert reg.active_archetype_conditions_for_modifier(conn, "install") == []
