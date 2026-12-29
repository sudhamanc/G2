"""registry_repository: parameterized SQL, guard serialization, guards (task 4.4)."""

from __future__ import annotations

import ast
import json
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg.errors
import pytest
from galaxy_common.db import RetryPolicy
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from service_catalog_fakedb import Provider, ScriptedDB

from service_catalog import registry_repository as reg
from service_catalog import repository as repo

NOW = datetime(2026, 1, 1, tzinfo=UTC)
ARCH = "11111111-1111-1111-1111-111111111111"
OTHER_ARCH = "22222222-2222-2222-2222-222222222222"
PATTERN = "33333333-3333-3333-3333-333333333333"
VARIANT_PATTERN = "44444444-4444-4444-4444-444444444444"
MODIFIER = "66666666-6666-6666-6666-666666666666"
OTHER_MODIFIER = "77777777-7777-7777-7777-777777777777"

DESIGN_GUARD_SQL = (
    "INSERT INTO service_catalog_registry_guard (guard_key, row_version) "
    "VALUES (%s, 1) ON CONFLICT (guard_key) DO UPDATE SET "
    "row_version = service_catalog_registry_guard.row_version + 1, "
    "updated_at = now()"
)


def conflict() -> psycopg.errors.SerializationFailure:
    return psycopg.errors.SerializationFailure("OC000 conflict")


def make_repo(db: ScriptedDB, sleeps: list[float] | None = None) -> repo.Repository:
    return repo.Repository(
        Provider(db),
        retry=RetryPolicy(5, 0.025, 0.4),
        sleep=(sleeps if sleeps is not None else []).append,
    )


def archetype_row(
    *,
    id: str = ARCH,
    code: str = "ship-and-bill",
    name: str = "Ship & Bill",
    description: str | None = None,
    status: str = "active",
    pattern_id: str = PATTERN,
    ponr_milestone: str = "Delivery confirmed",
    applicable_modifiers: str | list[str] = "[]",
    created_by: str = "sub-1",
) -> tuple[Any, ...]:
    return (
        id,
        code,
        name,
        description,
        status,
        pattern_id,
        ponr_milestone,
        applicable_modifiers,
        created_by,
        NOW,
        NOW,
    )


def variant_row(
    *,
    id: str = "55555555-5555-5555-5555-555555555555",
    archetype_id: str = ARCH,
    position: int = 0,
    pattern_id: str = VARIANT_PATTERN,
    ponr_milestone_override: str | None = None,
    condition: str | list[dict[str, str]] = "[]",
) -> tuple[Any, ...]:
    return (
        id,
        archetype_id,
        position,
        pattern_id,
        ponr_milestone_override,
        condition,
    )


def modifier_row(
    *,
    id: str = MODIFIER,
    code: str = "install",
    name: str = "Install",
    description: str | None = None,
    effect: str = "Toggles tech dispatch",
    value_type: str = "enumerated",
    minimum: int | None = None,
    maximum: int | None = None,
    allowed_values: str | list[str] = '["self", "pro", "takeover", "none"]',
    status: str = "active",
    created_by: str = "sub-1",
) -> tuple[Any, ...]:
    return (
        id,
        code,
        name,
        description,
        effect,
        value_type,
        minimum,
        maximum,
        allowed_values,
        status,
        created_by,
        NOW,
        NOW,
    )


# -- shared guard row (write-skew serializer, F-1 ---------------------------------


def test_guard_key_constant_is_the_design_literal() -> None:
    assert reg.REGISTRY_GUARD_KEY == "archetype-registry"


def test_upsert_registry_guard_uses_the_fixed_design_literal_with_bound_key() -> None:
    db = ScriptedDB()
    reg.upsert_registry_guard(db, "archetype-registry")
    assert len(db.executed) == 1
    sql, params = db.executed[0]
    assert sql == DESIGN_GUARD_SQL
    assert params == ("archetype-registry",)


def test_upsert_registry_guard_binds_key_never_interpolates() -> None:
    db = ScriptedDB()
    evil = "archetype-registry'; DROP TABLE service_catalog_registry_guard; --"
    reg.upsert_registry_guard(db, evil)
    sql, params = db.executed[0]
    assert evil not in sql and params == (evil,)
    assert sql.count("%s") == 1


def test_guard_upsert_is_first_in_an_occ_retried_transaction() -> None:
    db = ScriptedDB()
    db.on("UPDATE service_catalog_spec", conflict(), 1)
    sleeps: list[float] = []

    def work(conn: Any) -> str:
        reg.upsert_registry_guard(conn, reg.REGISTRY_GUARD_KEY)
        conn.execute(
            "UPDATE service_catalog_spec SET name = %s WHERE id = %s", ("a", "x")
        )
        return "ok"

    assert make_repo(db, sleeps).run(work) == "ok"
    sqls = db.sql()
    assert len(sqls) == 4  # two attempts, each guard first then the write
    assert sqls[0] == DESIGN_GUARD_SQL and sqls[2] == DESIGN_GUARD_SQL
    assert db.rolled_back[0][0] == DESIGN_GUARD_SQL  # attempt 1 discarded its increment
    assert db.committed[0][0] == DESIGN_GUARD_SQL  # attempt 2 committed guard first
    assert len(sleeps) == 1


def test_failing_body_rolls_back_the_guard_increment() -> None:
    db = ScriptedDB()

    def work(conn: Any) -> None:
        reg.upsert_registry_guard(conn, reg.REGISTRY_GUARD_KEY)
        raise TmfApiError(TmfErrorKind.STATE_CONFLICT, reason="StateConflict")

    with pytest.raises(TmfApiError):
        make_repo(db).run(work)
    assert db.committed == []
    assert db.rolled_back == [(DESIGN_GUARD_SQL, (reg.REGISTRY_GUARD_KEY,))]


# -- archetype insert / load / list -----------------------------------------------


def test_insert_archetype_inserts_row_then_variants_at_positions_zero_to_n_minus_one() -> (
    None
):
    db = ScriptedDB()
    db.on(
        "FROM service_catalog_archetype WHERE id = %s",
        [archetype_row(applicable_modifiers='["billingModel"]')],
    )
    db.on(
        "FROM service_catalog_archetype_variant",
        [
            variant_row(
                position=0,
                ponr_milestone_override="Construction complete",
                condition='[{"modifier": "buildRequired", "value": "yes"}]',
            )
        ],
    )
    out = reg.insert_archetype(
        db,
        archetype_id=ARCH,
        code="ship-and-bill",
        name="Ship & Bill",
        description=None,
        pattern_id=PATTERN,
        ponr_milestone="Delivery confirmed",
        applicable_modifiers=["billingModel"],
        created_by="sub-1",
        variants=[
            {
                "pattern_id": VARIANT_PATTERN,
                "ponr_milestone_override": "Construction complete",
                "condition": [{"modifier": "buildRequired", "value": "yes"}],
            },
            {"pattern_id": PATTERN, "condition": []},
        ],
    )
    insert_sql, insert_params = db.executed[0]
    assert insert_sql.startswith("INSERT INTO service_catalog_archetype (")
    assert "'active'" in insert_sql
    assert insert_params == (
        ARCH,
        "ship-and-bill",
        "Ship & Bill",
        None,
        PATTERN,
        "Delivery confirmed",
        '["billingModel"]',
        "sub-1",
    )
    variant_inserts = [
        (sql, params)
        for sql, params in db.executed
        if sql.startswith("INSERT INTO service_catalog_archetype_variant")
    ]
    assert len(variant_inserts) == 2
    assert [params[2] for _, params in variant_inserts] == [0, 1]
    for _, params in variant_inserts:
        assert str(uuid.UUID(params[0])) == params[0]
        assert params[1] == ARCH
    first = variant_inserts[0][1]
    assert first[3] == VARIANT_PATTERN
    assert first[4] == "Construction complete"
    assert json.loads(first[5]) == [{"modifier": "buildRequired", "value": "yes"}]
    second = variant_inserts[1][1]
    assert second[3] == PATTERN and second[4] is None and json.loads(second[5]) == []
    assert db.index_of("INSERT INTO service_catalog_archetype (") < db.index_of(
        "INSERT INTO service_catalog_archetype_variant"
    )
    assert out["id"] == ARCH and out["code"] == "ship-and-bill"
    assert out["applicable_modifiers"] == ["billingModel"]
    assert out["variants"][0]["condition"] == [
        {"modifier": "buildRequired", "value": "yes"}
    ]


def test_insert_archetype_unique_violation_maps_to_409_naming_code() -> None:
    db = ScriptedDB()
    db.on(
        "INSERT INTO service_catalog_archetype (",
        psycopg.errors.UniqueViolation("uq_sc_archetype_code"),
    )
    with pytest.raises(TmfApiError) as ei:
        reg.insert_archetype(
            db,
            archetype_id=ARCH,
            code="pure-service",
            name="Pure Service",
            description=None,
            pattern_id=PATTERN,
            ponr_milestone="Service activated",
            applicable_modifiers=["billingModel"],
            created_by="sub-1",
            variants=[{"pattern_id": VARIANT_PATTERN, "condition": []}],
        )
    assert ei.value.kind is TmfErrorKind.STATE_CONFLICT
    assert ei.value.reason == "StateConflict"
    assert "pure-service" in (ei.value.message or "")
    assert not any("service_catalog_archetype_variant" in s for s in db.sql())


def test_load_archetype_by_id_and_by_code_decode_jsonb_and_attach_variants() -> None:
    db = ScriptedDB()
    db.on(
        "FROM service_catalog_archetype WHERE id = %s",
        [archetype_row(applicable_modifiers='["billingModel", "install"]')],
    )
    db.on(
        "FROM service_catalog_archetype_variant",
        [variant_row(condition='[{"modifier": "install", "value": "pro"}]')],
    )
    arch = reg.load_archetype(db, ARCH)
    assert arch is not None
    assert arch["id"] == ARCH and arch["status"] == "active"
    assert arch["code"] == "ship-and-bill" and arch["name"] == "Ship & Bill"
    assert arch["pattern_id"] == PATTERN
    assert arch["ponr_milestone"] == "Delivery confirmed"
    assert arch["applicable_modifiers"] == ["billingModel", "install"]
    assert arch["created_by"] == "sub-1"
    assert arch["created_at"] is not None and arch["updated_at"] is not None
    assert arch["variants"][0]["condition"] == [{"modifier": "install", "value": "pro"}]
    assert db.executed[0][1] == (ARCH,)
    assert db.executed[1][1] == (ARCH,)

    by_code = ScriptedDB()
    by_code.on(
        "FROM service_catalog_archetype WHERE code = %s",
        [archetype_row(code="pure-service")],
    )
    by_code.on("FROM service_catalog_archetype_variant", [])
    arch2 = reg.load_archetype_by_code(by_code, "pure-service")
    assert arch2 is not None and arch2["code"] == "pure-service"
    assert arch2["variants"] == []
    assert "WHERE code = %s" in by_code.executed[0][0]
    assert by_code.executed[0][1] == ("pure-service",)

    missing = ScriptedDB()
    missing.on("FROM service_catalog_archetype WHERE id = %s", [])
    assert reg.load_archetype(missing, ARCH) is None
    assert reg.load_archetype_by_code(ScriptedDB(), "nope") is None


def test_list_archetypes_binds_status_code_and_paging_parameters() -> None:
    db = ScriptedDB()
    db.on(
        "SELECT COUNT(*) FROM service_catalog_archetype WHERE status = %s AND code = %s",
        [(7,)],
    )
    db.on(
        "FROM service_catalog_archetype WHERE status = %s AND code = %s ORDER BY",
        [
            archetype_row(id=ARCH, status="retired", code="pure-service"),
            archetype_row(id=OTHER_ARCH, status="retired", code="other"),
        ],
    )
    db.on(
        "FROM service_catalog_archetype_variant",
        [],
        [variant_row(archetype_id=OTHER_ARCH, condition="[]")],
    )
    total, items = reg.list_archetypes(
        db, status="retired", code="pure-service", offset=5, limit=2
    )
    assert total == 7 and len(items) == 2
    count_sql, count_params = db.executed[0]
    list_sql, list_params = db.executed[1]
    assert count_sql.endswith("WHERE status = %s AND code = %s")
    assert "WHERE status = %s AND code = %s" in list_sql
    assert "ORDER BY created_at, id LIMIT %s OFFSET %s" in list_sql
    assert count_params == ("retired", "pure-service")
    assert list_params == ("retired", "pure-service", 2, 5)
    assert "retired" not in count_sql + list_sql
    assert "pure-service" not in count_sql + list_sql
    assert items[0]["variants"] == []
    assert items[1]["variants"][0]["archetype_id"] == OTHER_ARCH


def test_list_archetypes_without_filters_has_no_where() -> None:
    db = ScriptedDB()
    db.on("SELECT COUNT(*) FROM service_catalog_archetype", [(0,)])
    db.on("FROM service_catalog_archetype ORDER BY", [])
    assert reg.list_archetypes(db, offset=0, limit=10) == (0, [])
    assert "WHERE" not in db.executed[0][0]
    assert "WHERE" not in db.executed[1][0]
    assert db.executed[0][1] == ()
    assert db.executed[1][1] == (10, 0)


# -- archetype content edit, guarded retirement, variant replacement --------------


def test_update_archetype_content_binds_effective_values() -> None:
    db = ScriptedDB()
    reg.update_archetype_content(
        db,
        ARCH,
        name="Ship and Bill",
        description="desc",
        pattern_id=PATTERN,
        ponr_milestone="Delivery confirmed",
        applicable_modifiers=["billingModel", "install"],
    )
    sql, params = db.executed[0]
    assert sql.startswith("UPDATE service_catalog_archetype SET ")
    assert "name = %s, description = %s" in sql
    assert "pattern_id = %s, ponr_milestone = %s" in sql
    assert "applicable_modifiers = %s::jsonb" in sql
    assert "updated_at = now() WHERE id = %s" in sql
    assert params[0] == "Ship and Bill" and params[1] == "desc"
    assert params[2] == PATTERN and params[3] == "Delivery confirmed"
    assert json.loads(params[4]) == ["billingModel", "install"]
    assert params[5] == ARCH
    assert sql.count("%s") == len(params)


def test_retire_archetype_is_guarded_active_only_and_returns_rowcount() -> None:
    db = ScriptedDB()
    db.on("UPDATE service_catalog_archetype", 1)
    assert reg.retire_archetype(db, ARCH) == 1
    sql, params = db.executed[0]
    assert sql == (
        "UPDATE service_catalog_archetype SET status = 'retired', "
        "updated_at = now() WHERE id = %s AND status = 'active'"
    )
    assert params == (ARCH,)

    no_op = ScriptedDB()
    no_op.on("UPDATE service_catalog_archetype", 0)
    assert reg.retire_archetype(no_op, ARCH) == 0


def test_replace_archetype_variants_deletes_then_inserts_positions_in_order() -> None:
    db = ScriptedDB()
    reg.replace_archetype_variants(
        db,
        ARCH,
        [
            {
                "pattern_id": VARIANT_PATTERN,
                "condition": [{"modifier": "buildRequired", "value": "yes"}],
            },
            {
                "pattern_id": PATTERN,
                "ponr_milestone_override": "Delivery confirmed",
                "condition": [],
            },
        ],
    )
    delete_sql, delete_params = db.executed[0]
    assert delete_sql == (
        "DELETE FROM service_catalog_archetype_variant WHERE archetype_id = %s"
    )
    assert delete_params == (ARCH,)
    inserts = db.executed[1:]
    assert len(inserts) == 2
    assert all(
        sql.startswith("INSERT INTO service_catalog_archetype_variant")
        for sql, _ in inserts
    )
    assert [params[2] for _, params in inserts] == [0, 1]
    assert inserts[0][1][1] == ARCH
    assert json.loads(inserts[0][1][5]) == [
        {"modifier": "buildRequired", "value": "yes"}
    ]
    assert inserts[1][1][4] == "Delivery confirmed"
    assert not any("DELETE FROM service_catalog_archetype " in sql for sql in db.sql())


# -- modifiers ---------------------------------------------------------------------


def test_insert_modifier_binds_domain_and_maps_unique_violation_to_409() -> None:
    db = ScriptedDB()
    db.on(
        "FROM service_catalog_modifier WHERE id = %s",
        [modifier_row(allowed_values='["self", "pro"]')],
    )
    out = reg.insert_modifier(
        db,
        modifier_id=MODIFIER,
        code="install",
        name="Install",
        description=None,
        effect="Toggles tech dispatch",
        value_type="enumerated",
        minimum=None,
        maximum=None,
        allowed_values=["self", "pro"],
        created_by="sub-1",
    )
    sql, params = db.executed[0]
    assert sql.startswith("INSERT INTO service_catalog_modifier (")
    assert "'active'" in sql and "%s::jsonb" in sql
    assert params == (
        MODIFIER,
        "install",
        "Install",
        None,
        "Toggles tech dispatch",
        "enumerated",
        None,
        None,
        '["self", "pro"]',
        "sub-1",
    )
    assert out["id"] == MODIFIER and out["value_type"] == "enumerated"
    assert out["allowed_values"] == ["self", "pro"]
    assert out["minimum"] is None and out["maximum"] is None

    duplicate = ScriptedDB()
    duplicate.on(
        "INSERT INTO service_catalog_modifier (",
        psycopg.errors.UniqueViolation("uq_sc_modifier_code"),
    )
    with pytest.raises(TmfApiError) as ei:
        reg.insert_modifier(
            duplicate,
            modifier_id=MODIFIER,
            code="install",
            name="Install",
            description=None,
            effect="e",
            value_type="enumerated",
            minimum=None,
            maximum=None,
            allowed_values=["self"],
            created_by="sub-1",
        )
    assert ei.value.kind is TmfErrorKind.STATE_CONFLICT
    assert ei.value.reason == "StateConflict"
    assert "install" in (ei.value.message or "")


def test_load_modifier_decodes_allowed_values_and_integer_bounds() -> None:
    db = ScriptedDB()
    db.on(
        "FROM service_catalog_modifier WHERE id = %s",
        [
            modifier_row(
                code="quantitySeat",
                name="Quantity / seat",
                effect="Per-unit provisioning and billing",
                value_type="integer",
                minimum=1,
                maximum=500,
                allowed_values="[]",
            )
        ],
    )
    integer_mod = reg.load_modifier(db, MODIFIER)
    assert integer_mod is not None
    assert integer_mod["id"] == MODIFIER
    assert integer_mod["code"] == "quantitySeat"
    assert integer_mod["value_type"] == "integer"
    assert integer_mod["minimum"] == 1 and integer_mod["maximum"] == 500
    assert integer_mod["allowed_values"] == []
    assert db.executed[0][1] == (MODIFIER,)

    by_code = ScriptedDB()
    by_code.on(
        "FROM service_catalog_modifier WHERE code = %s",
        [modifier_row(code="delivery", allowed_values='["onNet", "offNet"]')],
    )
    enum_mod = reg.load_modifier_by_code(by_code, "delivery")
    assert enum_mod is not None
    assert enum_mod["allowed_values"] == ["onNet", "offNet"]
    assert "WHERE code = %s" in by_code.executed[0][0]
    assert by_code.executed[0][1] == ("delivery",)

    missing = ScriptedDB()
    missing.on("FROM service_catalog_modifier WHERE id = %s", [])
    assert reg.load_modifier(missing, MODIFIER) is None
    assert reg.load_modifier_by_code(ScriptedDB(), "nope") is None


def test_list_modifiers_binds_status_code_and_paging_parameters() -> None:
    db = ScriptedDB()
    db.on(
        "SELECT COUNT(*) FROM service_catalog_modifier WHERE status = %s AND code = %s",
        [(4,)],
    )
    db.on(
        "FROM service_catalog_modifier WHERE status = %s AND code = %s ORDER BY",
        [
            modifier_row(status="retired", code="install"),
            modifier_row(id=OTHER_MODIFIER, status="retired", code="install"),
        ],
    )
    total, items = reg.list_modifiers(
        db, status="retired", code="install", offset=1, limit=2
    )
    assert total == 4 and len(items) == 2
    count_sql, count_params = db.executed[0]
    list_sql, list_params = db.executed[1]
    assert count_sql.endswith("WHERE status = %s AND code = %s")
    assert "WHERE status = %s AND code = %s" in list_sql
    assert "ORDER BY created_at, id LIMIT %s OFFSET %s" in list_sql
    assert count_params == ("retired", "install")
    assert list_params == ("retired", "install", 2, 1)
    assert "retired" not in count_sql + list_sql
    assert "install" not in count_sql + list_sql
    assert items[0]["code"] == "install" and items[1]["id"] == OTHER_MODIFIER

    unfiltered = ScriptedDB()
    unfiltered.on("SELECT COUNT(*) FROM service_catalog_modifier", [(0,)])
    unfiltered.on("FROM service_catalog_modifier ORDER BY", [])
    assert reg.list_modifiers(unfiltered, offset=0, limit=10) == (0, [])
    assert "WHERE" not in unfiltered.executed[0][0]
    assert "WHERE" not in unfiltered.executed[1][0]
    assert unfiltered.executed[0][1] == ()
    assert unfiltered.executed[1][1] == (10, 0)


def test_update_modifier_content_binds_effective_domain_and_bounds() -> None:
    db = ScriptedDB()
    reg.update_modifier_content(
        db,
        MODIFIER,
        name="Install",
        description=None,
        effect="New effect",
        minimum=None,
        maximum=None,
        allowed_values=["self", "pro", "takeover"],
    )
    sql, params = db.executed[0]
    assert sql.startswith("UPDATE service_catalog_modifier SET ")
    assert "name = %s, description = %s, effect = %s" in sql
    assert "minimum = %s, maximum = %s, allowed_values = %s::jsonb" in sql
    assert "updated_at = now() WHERE id = %s" in sql
    assert params[:3] == ("Install", None, "New effect")
    assert params[3] is None and params[4] is None
    assert json.loads(params[5]) == ["self", "pro", "takeover"]
    assert params[6] == MODIFIER
    assert sql.count("%s") == len(params)

    integer_db = ScriptedDB()
    reg.update_modifier_content(
        integer_db,
        MODIFIER,
        name="Quantity / seat",
        description="desc",
        effect="Per-unit",
        minimum=1,
        maximum=10000,
        allowed_values=[],
    )
    integer_params = integer_db.executed[0][1]
    assert integer_params[3] == 1 and integer_params[4] == 10000
    assert json.loads(integer_params[5]) == []


def test_retire_modifier_is_guarded_active_only_and_returns_rowcount() -> None:
    db = ScriptedDB()
    db.on("UPDATE service_catalog_modifier", 1)
    assert reg.retire_modifier(db, MODIFIER) == 1
    sql, params = db.executed[0]
    assert sql == (
        "UPDATE service_catalog_modifier SET status = 'retired', "
        "updated_at = now() WHERE id = %s AND status = 'active'"
    )
    assert params == (MODIFIER,)

    no_op = ScriptedDB()
    no_op.on("UPDATE service_catalog_modifier", 0)
    assert reg.retire_modifier(no_op, MODIFIER) == 0


# -- local guard queries -----------------------------------------------------------


def test_archetype_referrer_for_pattern_checks_base_then_variant_any_status() -> None:
    base = ScriptedDB()
    base.on(
        "SELECT id, code, status FROM service_catalog_archetype WHERE pattern_id = %s",
        [(ARCH, "managed-hardware-service", "retired")],
    )
    ref = reg.archetype_referrer_for_pattern(base, PATTERN)
    assert ref == {
        "id": ARCH,
        "code": "managed-hardware-service",
        "status": "retired",
        "reference": "base",
    }
    assert len(base.executed) == 1
    sql, params = base.executed[0]
    assert sql == (
        "SELECT id, code, status FROM service_catalog_archetype "
        "WHERE pattern_id = %s ORDER BY created_at, id LIMIT 1"
    )
    assert params == (PATTERN,)
    assert "status =" not in sql  # any status: active or retired

    variant = ScriptedDB()
    variant.on(
        "SELECT id, code, status FROM service_catalog_archetype WHERE pattern_id = %s",
        [],
    )
    variant.on(
        "SELECT a.id, a.code, a.status FROM service_catalog_archetype_variant",
        [(OTHER_ARCH, "managed-hardware-service", "active")],
    )
    ref2 = reg.archetype_referrer_for_pattern(variant, VARIANT_PATTERN)
    assert ref2 == {
        "id": OTHER_ARCH,
        "code": "managed-hardware-service",
        "status": "active",
        "reference": "variant",
    }
    sql2, params2 = variant.executed[1]
    assert "JOIN service_catalog_archetype a ON a.id = v.archetype_id" in sql2
    assert "WHERE v.pattern_id = %s" in sql2 and "status =" not in sql2
    assert params2 == (VARIANT_PATTERN,)

    none_db = ScriptedDB()
    none_db.on(
        "SELECT id, code, status FROM service_catalog_archetype WHERE pattern_id = %s",
        [],
    )
    none_db.on(
        "SELECT a.id, a.code, a.status FROM service_catalog_archetype_variant", []
    )
    assert reg.archetype_referrer_for_pattern(none_db, PATTERN) is None
    assert len(none_db.executed) == 2


def test_active_archetype_pattern_refs_base_and_variant_excluding_candidate() -> None:
    db = ScriptedDB()
    db.on(
        "SELECT id, code, pattern_id FROM service_catalog_archetype "
        "WHERE status = 'active'",
        [
            (ARCH, "pure-service", PATTERN),
            (OTHER_ARCH, "shared-connectivity", VARIANT_PATTERN),
        ],
    )
    db.on(
        "SELECT a.id, a.code, v.pattern_id FROM service_catalog_archetype_variant",
        [(OTHER_ARCH, "shared-connectivity", PATTERN)],
    )
    refs = reg.active_archetype_pattern_refs(db, exclude_archetype_id=OTHER_ARCH)
    assert refs == [
        {
            "archetype_id": ARCH,
            "code": "pure-service",
            "pattern_id": PATTERN,
            "reference": "base",
        }
    ]
    assert len(db.executed) == 2
    for sql, params in db.executed:
        assert "status = 'active'" in sql
        assert params == ()

    all_db = ScriptedDB()
    all_db.on(
        "SELECT id, code, pattern_id FROM service_catalog_archetype "
        "WHERE status = 'active'",
        [(OTHER_ARCH, "shared-connectivity", VARIANT_PATTERN)],
    )
    all_db.on(
        "SELECT a.id, a.code, v.pattern_id FROM service_catalog_archetype_variant",
        [(OTHER_ARCH, "shared-connectivity", PATTERN)],
    )
    all_refs = reg.active_archetype_pattern_refs(all_db)
    assert all_refs == [
        {
            "archetype_id": OTHER_ARCH,
            "code": "shared-connectivity",
            "pattern_id": VARIANT_PATTERN,
            "reference": "base",
        },
        {
            "archetype_id": OTHER_ARCH,
            "code": "shared-connectivity",
            "pattern_id": PATTERN,
            "reference": "variant",
        },
    ]


def test_active_archetypes_applying_modifier_evaluates_jsonb_in_memory() -> None:
    db = ScriptedDB()
    db.on(
        "SELECT id, code, applicable_modifiers FROM service_catalog_archetype "
        "WHERE status = 'active'",
        [
            (ARCH, "managed-hardware-service", '["billingModel", "install"]'),
            (OTHER_ARCH, "pure-service", ["billingModel", "quantitySeat"]),
        ],
    )
    found = reg.active_archetypes_applying_modifier(db, "install")
    assert found == [{"id": ARCH, "code": "managed-hardware-service"}]
    sql, params = db.executed[0]
    assert params == ()
    assert "install" not in sql
    assert "WHERE status = 'active'" in sql
    where = sql.split("WHERE", 1)[1]
    assert "applicable_modifiers" not in where
    assert "@>" not in sql and "LIKE" not in sql and "ANY" not in sql
    assert reg.active_archetypes_applying_modifier(db, "magic") == []


def test_active_archetype_conditions_for_modifier_evaluates_jsonb_in_memory() -> None:
    db = ScriptedDB()
    db.on(
        "SELECT a.id, a.code, v.condition FROM service_catalog_archetype_variant",
        [
            (
                ARCH,
                "managed-hardware-service",
                (
                    '[{"modifier": "install", "value": "pro"}, '
                    '{"modifier": "delivery", "value": "offNet"}]'
                ),
            ),
            (
                OTHER_ARCH,
                "pure-service",
                [{"modifier": "billingModel", "value": "usage"}],
            ),
        ],
    )
    found = reg.active_archetype_conditions_for_modifier(db, "install")
    assert found == [
        {
            "archetype_id": ARCH,
            "code": "managed-hardware-service",
            "modifier": "install",
            "value": "pro",
        }
    ]
    sql, params = db.executed[0]
    assert params == ()
    assert "install" not in sql
    assert "JOIN service_catalog_archetype a ON a.id = v.archetype_id" in sql
    assert "WHERE a.status = 'active'" in sql
    where = sql.split("WHERE", 1)[1]
    assert "condition" not in where
    assert reg.active_archetype_conditions_for_modifier(db, "magic") == []


# -- parameterization and source-level proofs ----------------------------------------


def test_every_statement_is_parameterized_with_hostile_values() -> None:
    db = ScriptedDB()
    evil = "x'; DROP TABLE service_catalog_archetype; --"
    reg.upsert_registry_guard(db, evil)
    for status, code in (
        (evil, evil),
        (evil, None),
        (None, evil),
        (None, None),
    ):
        reg.list_archetypes(db, status=status, code=code, offset=0, limit=1)
        reg.list_modifiers(db, status=status, code=code, offset=0, limit=1)
    reg.load_archetype(db, evil)
    reg.load_archetype_by_code(db, evil)
    reg.load_modifier(db, evil)
    reg.load_modifier_by_code(db, evil)
    reg.insert_archetype(
        db,
        archetype_id=evil,
        code=evil,
        name=evil,
        description=evil,
        pattern_id=evil,
        ponr_milestone=evil,
        applicable_modifiers=[evil],
        created_by=evil,
        variants=[
            {
                "pattern_id": evil,
                "ponr_milestone_override": evil,
                "condition": [{"modifier": evil, "value": evil}],
            }
        ],
    )
    reg.update_archetype_content(
        db,
        evil,
        name=evil,
        description=evil,
        pattern_id=evil,
        ponr_milestone=evil,
        applicable_modifiers=[evil],
    )
    reg.replace_archetype_variants(
        db, evil, [{"pattern_id": evil, "condition": [{"modifier": evil}]}]
    )
    reg.retire_archetype(db, evil)
    reg.insert_modifier(
        db,
        modifier_id=evil,
        code=evil,
        name=evil,
        description=evil,
        effect=evil,
        value_type="enumerated",
        minimum=None,
        maximum=None,
        allowed_values=[evil],
        created_by=evil,
    )
    reg.update_modifier_content(
        db,
        evil,
        name=evil,
        description=evil,
        effect=evil,
        minimum=None,
        maximum=None,
        allowed_values=[evil],
    )
    reg.retire_modifier(db, evil)
    reg.archetype_referrer_for_pattern(db, evil)
    reg.active_archetype_pattern_refs(db, exclude_archetype_id=evil)
    reg.active_archetypes_applying_modifier(db, evil)
    reg.active_archetype_conditions_for_modifier(db, evil)

    assert len(db.executed) > 30
    for sql, params in db.executed:
        assert evil not in sql, sql
        assert sql.count("%s") == len(params), (sql, params)
        assert sql.isascii()


def test_source_proves_no_definition_delete_and_no_fstring_or_concat_sql() -> None:
    src = Path(reg.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)

    execute_calls = 0
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "execute"
            and node.args
        ):
            execute_calls += 1
            assert isinstance(node.args[0], (ast.Name, ast.Constant))
    assert execute_calls > 10

    for node in ast.walk(tree):
        assert not (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add)), (
            ast.dump(node)
        )
        if isinstance(node, ast.JoinedStr):
            literal = " ".join(
                part.value
                for part in node.values
                if isinstance(part, ast.Constant) and isinstance(part.value, str)
            ).upper()
            assert not any(
                keyword in literal
                for keyword in (
                    "SELECT ",
                    "INSERT ",
                    "UPDATE ",
                    "DELETE ",
                    "FROM ",
                    "WHERE ",
                )
            ), literal

    deletes = set(re.findall(r"DELETE FROM ([a-z_]+)", src))
    assert deletes == {"service_catalog_archetype_variant"}
    assert re.search(r"DELETE\s+FROM\s+service_catalog_archetype\b", src) is None
    assert re.search(r"DELETE\s+FROM\s+service_catalog_modifier\b", src) is None
    assert re.search(r"DELETE\s+FROM\s+service_catalog_registry_guard", src) is None
