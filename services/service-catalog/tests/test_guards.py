"""Pattern, dry-run and rule work functions with guard-row writes (task 2.4)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from memstore import RecordingSink
from service_catalog_fakedb import Provider, ScriptedDB

from service_catalog import registry_repository as reg_repo
from service_catalog import repository as repo
from service_catalog.known_systems import ConfigKnownSystems
from service_catalog.patterns import PatternService

NOW = datetime(2026, 1, 1, tzinfo=UTC)
SPEC = str(uuid.uuid4())
OTHER = str(uuid.uuid4())
PAT = str(uuid.uuid4())
PSV = str(uuid.uuid4())
RULE = str(uuid.uuid4())
OLD = str(uuid.uuid4())


def spec_row(status: str = "active") -> tuple[Any, ...]:
    return (
        SPEC,
        "f",
        "F",
        1,
        "n",
        None,
        "CFS",
        status,
        None,
        0,
        NOW,
        NOW,
        "dev",
        None,
        None,
    )


def pat_row(status: str = "published", spec: str = SPEC) -> tuple[Any, ...]:
    return (
        PAT,
        spec,
        1,
        None,
        None,
        status,
        "1.0",
        3,
        {"steps": []},
        "a" * 64,
        0,
        NOW,
        NOW,
    )


# -- patterns -------------------------------------------------------------------


def test_create_pattern_bumps_spec_row_g3_and_numbers_per_spec() -> None:
    db = ScriptedDB()
    db.on("FROM service_catalog_spec WHERE id", [spec_row("draft")])
    db.on("COALESCE(MAX", [(2,)])
    db.on("FROM service_catalog_pattern WHERE id", [pat_row("draft")])
    repo.create_pattern(
        db,
        spec_id=SPEC,
        name=None,
        description=None,
        dsl_version="1.0",
        step_count=3,
        content={"steps": []},
        content_sha256="a" * 64,
    )
    insert = next(
        p for s, p in db.executed if s.startswith("INSERT INTO service_catalog_pattern")
    )
    assert insert[2] == 3
    assert db.index_of("INSERT INTO service_catalog_pattern") < db.index_of(
        "UPDATE service_catalog_spec SET row_version"
    )


def test_create_pattern_on_retired_or_unknown_spec() -> None:
    db = ScriptedDB()
    db.on("FROM service_catalog_spec WHERE id", [spec_row("retired")])
    with pytest.raises(TmfApiError) as ei:
        repo.create_pattern(
            db,
            spec_id=SPEC,
            name=None,
            description=None,
            dsl_version="1.0",
            step_count=1,
            content={},
            content_sha256="a" * 64,
        )
    assert ei.value.reason == "StateConflict" and db.writes() == []
    db2 = ScriptedDB()
    db2.on("FROM service_catalog_spec WHERE id", [])
    with pytest.raises(TmfApiError) as ei:
        repo.create_pattern(
            db2,
            spec_id=SPEC,
            name=None,
            description=None,
            dsl_version="1.0",
            step_count=1,
            content={},
            content_sha256="a" * 64,
        )
    assert ei.value.reason == "UnknownReference"


def test_pattern_edit_and_transition_bump_row_version() -> None:
    db = ScriptedDB()
    repo.update_pattern_content(
        db,
        PAT,
        name="n",
        description=None,
        content={"steps": []},
        dsl_version="1.0",
        step_count=0,
        content_sha256="b" * 64,
    )
    repo.update_pattern_content(db, PAT, name="n", description=None, content=None)
    repo.set_pattern_lifecycle(db, PAT, current="test", new="published")
    assert all("row_version = row_version + 1" in s for s in db.sql())


def test_attach_bumps_pattern_row_then_writes_spec_pointer_g3() -> None:
    db = ScriptedDB()
    db.on("FROM service_catalog_spec WHERE id", [spec_row("active")])
    db.on("FROM service_catalog_pattern WHERE id", [pat_row("published")])
    repo.attach_pattern(db, SPEC, PAT)
    assert db.writes()[0].startswith("UPDATE service_catalog_pattern SET row_version")
    assert "SET fulfillment_pattern_id = %s" in db.writes()[1]
    assert "lifecycle_status = 'active'" in db.writes()[1]


@pytest.mark.parametrize(
    ("spec_status", "pattern", "reason"),
    [
        ("active", pat_row("draft"), "InvalidPatternReference"),
        ("active", pat_row("published", spec=OTHER), "InvalidPatternReference"),
        ("draft", pat_row("published"), "StateConflict"),
        ("active", None, "UnknownReference"),
    ],
)
def test_attach_rejections_write_nothing(
    spec_status: str, pattern: Any, reason: str
) -> None:
    db = ScriptedDB()
    db.on("FROM service_catalog_spec WHERE id", [spec_row(spec_status)])
    db.on("FROM service_catalog_pattern WHERE id", [pattern] if pattern else [])
    with pytest.raises(TmfApiError) as ei:
        repo.attach_pattern(db, SPEC, PAT)
    assert ei.value.reason == reason
    assert db.writes() == []
    if reason == "InvalidPatternReference" and pattern[1] == OTHER:
        assert OTHER in (ei.value.message or "") and SPEC in (ei.value.message or "")


def test_detach_requires_active_spec() -> None:
    db = ScriptedDB()
    db.on("FROM service_catalog_spec WHERE id", [spec_row("retired")])
    with pytest.raises(TmfApiError):
        repo.detach_pattern(db, SPEC)
    ok = ScriptedDB()
    ok.on("FROM service_catalog_spec WHERE id", [spec_row("active")])
    repo.detach_pattern(ok, SPEC)
    assert "fulfillment_pattern_id = NULL" in ok.writes()[0]


def test_delete_pattern_removes_dry_runs_and_bumps_spec() -> None:
    db = ScriptedDB()
    db.on("FROM service_catalog_pattern WHERE id", [pat_row("draft")])
    db.on("FROM service_catalog_spec WHERE fulfillment_pattern_id", [])
    repo.delete_pattern(db, PAT)
    assert db.writes() == [
        "DELETE FROM service_catalog_dry_run WHERE pattern_id = %s",
        "DELETE FROM service_catalog_pattern WHERE id = %s",
        repo._BUMP_SPEC,
    ]


@pytest.mark.parametrize("status", ["published", "retired"])
def test_delete_pattern_refuses_published_or_retired(status: str) -> None:
    db = ScriptedDB()
    db.on("FROM service_catalog_pattern WHERE id", [pat_row(status)])
    with pytest.raises(TmfApiError) as ei:
        repo.delete_pattern(db, PAT)
    assert ei.value.reason == "StateConflict" and db.writes() == []


def test_delete_pattern_refuses_referenced() -> None:
    db = ScriptedDB()
    db.on("FROM service_catalog_pattern WHERE id", [pat_row("test")])
    db.on("FROM service_catalog_spec WHERE fulfillment_pattern_id", [(SPEC,)])
    with pytest.raises(TmfApiError) as ei:
        repo.delete_pattern(db, PAT)
    assert SPEC in (ei.value.message or "")


# -- dry runs ---------------------------------------------------------------------


def test_dry_run_upsert_then_prune_in_order() -> None:
    db = ScriptedDB()
    repo.record_dry_run(db, PAT, "h" * 64, "user-1")
    up, prune = db.executed
    assert "ON CONFLICT (pattern_id, content_sha256) DO UPDATE" in up[0]
    assert (
        "NOT IN" in prune[0]
        and "ORDER BY created_at DESC, id DESC LIMIT %s" in prune[0]
    )
    assert prune[1] == (PAT, PAT, 3)


def test_ten_edit_dry_run_cycles_leave_at_most_three_rows() -> None:
    rows: list[dict[str, Any]] = []
    clock = [0]

    def upsert(p: tuple[Any, ...]) -> int:
        clock[0] += 1
        for r in rows:
            if (r["pattern"], r["sha"]) == (p[1], p[2]):
                r["t"] = clock[0]
                return 1
        rows.append({"id": p[0], "pattern": p[1], "sha": p[2], "t": clock[0]})
        return 1

    def prune(p: tuple[Any, ...]) -> int:
        keep = sorted(
            (r for r in rows if r["pattern"] == p[1]),
            key=lambda r: (r["t"], r["id"]),
            reverse=True,
        )[: p[2]]
        rows[:] = [r for r in rows if r["pattern"] != p[0] or r in keep]
        return 1

    db = ScriptedDB()
    db.on("INSERT INTO service_catalog_dry_run", upsert)
    db.on(
        "DELETE FROM service_catalog_dry_run WHERE pattern_id = %s AND id NOT IN", prune
    )
    for i in range(10):
        repo.record_dry_run(db, PAT, f"{i:064d}", "u")
    assert len(rows) == 3
    assert {r["sha"] for r in rows} == {f"{i:064d}" for i in (7, 8, 9)}


def test_has_dry_run_matches_current_hash_only() -> None:
    db = ScriptedDB()
    db.on("FROM service_catalog_dry_run", [(str(uuid.uuid4()),)])
    assert repo.has_dry_run(db, PAT, "h" * 64) is True
    assert db.executed[0][1] == (PAT, "h" * 64)
    db2 = ScriptedDB()
    db2.on("FROM service_catalog_dry_run", [])
    assert repo.has_dry_run(db2, PAT, "x" * 64) is False


# -- rules (G1/G2) -----------------------------------------------------------------


def test_activation_guard_writes_in_documented_order() -> None:
    db = ScriptedDB()
    db.on("INSERT INTO service_catalog_rule_head", [(OLD,)])
    db.on("UPDATE service_catalog_spec", 2)
    db.on("UPDATE service_catalog_rule SET lifecycle_status", 1)
    retired = repo.activate_rule(db, RULE, PSV, [SPEC, OTHER, SPEC])
    assert retired == OLD
    w = db.writes()
    assert (
        "INSERT INTO service_catalog_rule_head" in w[0]
        and "ON CONFLICT (product_spec_id, environment) DO UPDATE" in w[0]
    )  # G1 (1)
    assert "id = ANY(%s::uuid[]) AND lifecycle_status = 'active'" in w[1]  # G2
    assert db.executed[1][1] == ([SPEC, OTHER],)  # de-duplicated targets
    states = [
        p
        for s, p in db.executed
        if s.startswith("UPDATE service_catalog_rule SET lifecycle_status")
    ]
    assert states == [
        ("retired", OLD, "active"),
        ("active", RULE, "draft"),
    ]  # (2) then (3)
    assert "UPDATE service_catalog_rule_head SET active_rule_id" in w[
        4
    ] and db.executed[-1][1] == (RULE, PSV, "dev")  # (4)


def test_activation_without_predecessor_writes_head_first() -> None:
    db = ScriptedDB()
    db.on("INSERT INTO service_catalog_rule_head", [(None,)])
    db.on("UPDATE service_catalog_spec", 1)
    assert repo.activate_rule(db, RULE, PSV, [SPEC]) is None
    assert "rule_head" in db.writes()[0]
    assert (
        len([s for s in db.sql() if s.startswith("UPDATE service_catalog_rule SET")])
        == 1
    )


def test_activation_g2_rowcount_mismatch_is_reference_not_active() -> None:
    db = ScriptedDB()
    db.on("INSERT INTO service_catalog_rule_head", [(None,)])
    db.on("UPDATE service_catalog_spec", 1)
    with pytest.raises(TmfApiError) as ei:
        repo.activate_rule(db, RULE, PSV, [SPEC, OTHER])
    assert ei.value.reason == "ReferenceNotActive"
    assert not [s for s in db.sql() if s.startswith("UPDATE service_catalog_rule SET")]


def test_activating_non_draft_rule_is_state_conflict() -> None:
    db = ScriptedDB()
    db.on("INSERT INTO service_catalog_rule_head", [(None,)])
    db.on("UPDATE service_catalog_spec", 1)
    db.on("UPDATE service_catalog_rule SET lifecycle_status", 0)
    with pytest.raises(TmfApiError) as ei:
        repo.activate_rule(db, RULE, PSV, [SPEC])
    assert ei.value.reason == "StateConflict"


def test_retire_rule_writes_head_then_rule_then_clears_pointer() -> None:
    db = ScriptedDB()
    db.on("INSERT INTO service_catalog_rule_head", [(RULE,)])
    repo.retire_rule(db, RULE, PSV)
    w = db.writes()
    assert "rule_head" in w[0] and w[1].startswith(
        "UPDATE service_catalog_rule SET lifecycle_status"
    )
    assert db.executed[-1][1] == (None, PSV, "dev")
    bad = ScriptedDB()
    bad.on("UPDATE service_catalog_rule SET lifecycle_status", 0)
    with pytest.raises(TmfApiError):
        repo.retire_rule(bad, RULE, PSV)


def test_rule_create_numbers_per_product_spec_and_targets_ordered() -> None:
    db = ScriptedDB()
    db.on("COALESCE(MAX", [(1,)])
    db.on(
        "FROM service_catalog_rule WHERE id",
        [(RULE, PSV, 2, "draft", "1", [], 0, NOW, NOW, "dev")],
    )
    db.on("FROM service_catalog_rule_target", [])
    targets: list[dict[str, Any]] = [
        {
            "spec_id": SPEC,
            "service_role": "CFS",
            "multiplicity": "perSite",
            "mappings": [{"from": "a", "to": "b"}],
            "product_link_check": "linked",
        },
        {
            "spec_id": OTHER,
            "service_role": "RFS",
            "multiplicity": "perItem",
            "product_link_check": "notLinked",
        },
    ]
    repo.create_rule(
        db,
        product_spec_id=PSV,
        version=None,
        condition_version="1",
        condition=[],
        targets=targets,
    )
    assert (
        next(
            p
            for s, p in db.executed
            if s.startswith("INSERT INTO service_catalog_rule ")
        )[2]
        == 2
    )
    ti = [
        p
        for s, p in db.executed
        if s.startswith("INSERT INTO service_catalog_rule_target")
    ]
    assert (
        [p[2] for p in ti] == [0, 1]
        and ti[0][6] == '[{"from": "a", "to": "b"}]'
        and ti[1][6] == "[]"
    )


def test_rule_edit_and_delete_are_draft_only() -> None:
    db = ScriptedDB()
    db.on("UPDATE service_catalog_rule SET", 0)
    with pytest.raises(TmfApiError) as ei:
        repo.update_rule_content(db, RULE, condition=[], targets=None)
    assert ei.value.reason == "StateConflict"
    db2 = ScriptedDB()
    db2.on(
        "FROM service_catalog_rule WHERE id",
        [(RULE, PSV, 1, "active", "1", [], 0, NOW, NOW, "dev")],
    )
    db2.on("FROM service_catalog_rule_target", [])
    with pytest.raises(TmfApiError):
        repo.delete_rule(db2, RULE)
    assert db2.writes() == []


def test_referrer_query_joins_targets_to_rules_by_state() -> None:
    db = ScriptedDB()
    db.on("FROM service_catalog_rule_target t JOIN", [(RULE, "active", PSV, 3)])
    got = repo.rule_referrer_of_spec(db, SPEC, states=("active",))
    assert got == {
        "id": RULE,
        "lifecycle_status": "active",
        "product_spec_id": PSV,
        "version_number": 3,
    }
    assert db.executed[0][1] == (SPEC, ["active"])
    assert "r.lifecycle_status = ANY(%s::text[])" in db.executed[0][0]
    empty = ScriptedDB()
    empty.on("FROM service_catalog_rule_target t JOIN", [])
    assert repo.rule_referrer_of_spec(empty, SPEC, states=("active",)) is None
    assert repo.pattern_referrer(empty, PAT) is None


def test_find_active_rule_and_mark_published() -> None:
    db = ScriptedDB()
    db.on("lifecycle_status = 'active' ORDER BY", [])
    assert repo.find_active_rule(db, PSV) is None
    repo.mark_outbox_published(db, "1")
    assert "published_at IS NULL" in db.executed[-1][0]


# -- pattern retirement guard serialization (task 5.8) -------------------------

KNOWN = ConfigKnownSystems.from_env({})
ARCH = str(uuid.uuid4())


class OCCConflict(Exception):
    """Injected DSQL serialization conflict (SQLSTATE 40001)."""

    sqlstate = "40001"


def _retirement_service(db: ScriptedDB, sink: Any = None) -> PatternService:
    return PatternService(
        repo.Repository(Provider(db), sleep=lambda _: None), KNOWN, sink=sink
    )


def test_retirement_upserts_the_registry_guard_as_the_first_statement() -> None:
    db = ScriptedDB()
    db.on(
        "FROM service_catalog_pattern WHERE id",
        [pat_row("published")],
        [pat_row("retired")],
    )
    sink = RecordingSink()
    out = _retirement_service(db, sink).update(PAT, {"lifecycleStatus": "retired"})
    assert out["lifecycleStatus"] == "retired"
    first_sql, first_params = db.executed[0]
    assert first_sql.startswith("INSERT INTO service_catalog_registry_guard")
    assert first_params == (reg_repo.REGISTRY_GUARD_KEY,)
    assert db.index_of("service_catalog_registry_guard") == 0
    assert db.index_of("service_catalog_registry_guard") < db.index_of(
        "FROM service_catalog_pattern WHERE id"
    )
    assert db.index_of("service_catalog_registry_guard") < db.index_of(
        "UPDATE service_catalog_pattern SET lifecycle_status"
    )
    assert db.rolled_back == []
    assert sink.events == [("pattern", PAT, "published", "retired")]


@pytest.mark.parametrize(
    ("fragment", "reference", "status"),
    [
        ("FROM service_catalog_archetype WHERE pattern_id", "base", "active"),
        ("FROM service_catalog_archetype WHERE pattern_id", "base", "retired"),
        ("FROM service_catalog_archetype_variant v JOIN", "variant", "active"),
        ("FROM service_catalog_archetype_variant v JOIN", "variant", "retired"),
    ],
)
def test_retirement_refused_for_archetype_reference_rolls_back_the_guard(
    fragment: str, reference: str, status: str
) -> None:
    db = ScriptedDB()
    db.on("FROM service_catalog_pattern WHERE id", [pat_row("published")])
    db.on(fragment, [(ARCH, "managed-hardware-service", status)])
    sink = RecordingSink()
    with pytest.raises(TmfApiError) as ei:
        _retirement_service(db, sink).update(PAT, {"lifecycleStatus": "retired"})
    assert ei.value.kind is TmfErrorKind.STATE_CONFLICT
    assert ei.value.reason == "StateConflict"
    assert (
        ei.value.message
        == "Cannot retire: referenced by archetype 'managed-hardware-service'"
    )
    assert "UPDATE service_catalog_pattern SET lifecycle_status" not in db.sql()
    assert db.committed == []
    assert db.executed[0][0].startswith("INSERT INTO service_catalog_registry_guard")
    assert any("service_catalog_registry_guard" in s for s, _ in db.rolled_back)
    assert sink.events == []


def test_retirement_retry_after_guard_conflict_revalidates_and_rolls_back() -> None:
    db = ScriptedDB()
    db.on("FROM service_catalog_pattern WHERE id", [pat_row("published")])
    referrer_calls = {"n": 0}

    def referrer(params: tuple[Any, ...]) -> list[tuple[Any, ...]]:
        referrer_calls["n"] += 1
        if referrer_calls["n"] == 1:
            return []  # snapshot before the concurrent archetype create commits
        return [(ARCH, "managed-hardware-service", "active")]

    db.on("FROM service_catalog_archetype WHERE pattern_id", referrer)
    update_calls = {"n": 0}

    def lifecycle(params: tuple[Any, ...]) -> Any:
        update_calls["n"] += 1
        if update_calls["n"] == 1:
            raise OCCConflict()
        return 1

    db.on("UPDATE service_catalog_pattern SET lifecycle_status", lifecycle)
    sink = RecordingSink()
    with pytest.raises(TmfApiError) as ei:
        _retirement_service(db, sink).update(PAT, {"lifecycleStatus": "retired"})
    assert ei.value.reason == "StateConflict"
    assert (
        ei.value.message
        == "Cannot retire: referenced by archetype 'managed-hardware-service'"
    )
    assert referrer_calls["n"] == 2  # the whole body was retried and re-validated
    assert update_calls["n"] == 1
    assert db.committed == []
    assert (
        sum(1 for s, _ in db.rolled_back if "service_catalog_registry_guard" in s) == 2
    )
    assert sink.events == []


def test_retirement_retry_exhaustion_is_503_and_commits_nothing() -> None:
    db = ScriptedDB()
    db.on("FROM service_catalog_pattern WHERE id", [pat_row("published")])

    def guard(params: tuple[Any, ...]) -> Any:
        raise OCCConflict()

    db.on("service_catalog_registry_guard", guard)
    sink = RecordingSink()
    with pytest.raises(TmfApiError) as ei:
        _retirement_service(db, sink).update(PAT, {"lifecycleStatus": "retired"})
    assert ei.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert ei.value.reason == "ServiceUnavailable"
    assert (
        sum(1 for s, _ in db.rolled_back if "service_catalog_registry_guard" in s) == 5
    )
    assert db.committed == []
    assert sink.events == []


def test_publish_transition_does_not_upsert_the_registry_guard() -> None:
    db = ScriptedDB()
    db.on(
        "FROM service_catalog_pattern WHERE id",
        [pat_row("test")],
        [pat_row("published")],
    )
    db.on("FROM service_catalog_dry_run", [(str(uuid.uuid4()),)])
    out = _retirement_service(db).update(PAT, {"lifecycleStatus": "published"})
    assert out["lifecycleStatus"] == "published"
    assert "service_catalog_registry_guard" not in " ".join(db.sql())
