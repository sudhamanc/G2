"""Repository core (task 2.3): unit of work with whole-unit OCC retry, 503 on
exhaustion, parameterized SQL, spec/characteristic work functions."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any

import psycopg.errors
import pytest
from galaxy_common.db import ConnectionProvider, RetryPolicy
from galaxy_common.events import OutboxRow, Publisher
from galaxy_common.outbox import OutboxBinding
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from service_catalog_fakedb import Provider, Result, ScriptedDB

from service_catalog import events
from service_catalog import repository as repo

NOW = datetime(2026, 1, 1, tzinfo=UTC)
SPEC_ID = str(uuid.uuid4())
EVIL = "x'; DROP TABLE service_catalog_spec; --"


def spec_row(status: str = "draft", **kw: Any) -> tuple[Any, ...]:
    return (
        kw.get("id", SPEC_ID),
        "fam",
        "Fam",
        kw.get("version", 1),
        "n",
        None,
        "CFS",
        status,
        None,
        0,
        NOW,
        NOW,
        kw.get("environment", "dev"),
        kw.get("valid_from"),
        kw.get("valid_to"),
    )


def make_repo(db: ScriptedDB, sleeps: list[float] | None = None) -> repo.Repository:
    return repo.Repository(
        Provider(db),
        retry=RetryPolicy(5, 0.025, 0.4),
        sleep=(sleeps if sleeps is not None else []).append,
    )


def conflict() -> psycopg.errors.SerializationFailure:
    return psycopg.errors.SerializationFailure("OC000 conflict")


# -- unit of work -----------------------------------------------------------


def test_retry_reruns_whole_unit_and_rereads_snapshot() -> None:
    db = ScriptedDB()
    db.on(
        "FROM service_catalog_spec WHERE id", [spec_row("draft")], [spec_row("retired")]
    )
    db.on("UPDATE service_catalog_spec", conflict(), 1)
    sleeps: list[float] = []

    def work(conn: Any) -> str:
        spec = repo.load_spec(conn, SPEC_ID, with_characteristics=False)
        assert spec is not None
        conn.execute(
            "UPDATE service_catalog_spec SET name = %s WHERE id = %s", ("a", SPEC_ID)
        )
        return str(spec["lifecycle_status"])

    # first attempt read `draft` then conflicted; the retry re-read the new snapshot
    assert make_repo(db, sleeps).run(work) == "retired"
    reads = [s for s in db.sql() if s.startswith("SELECT")]
    assert len(reads) == 2
    assert len(sleeps) == 1 and 0 <= sleeps[0] <= 0.025
    assert len(db.rolled_back) >= 2 and len(db.committed) == 2  # attempt 1 rolled back


def test_exhaustion_maps_to_503_with_nothing_committed() -> None:
    db = ScriptedDB()
    db.on("UPDATE", conflict())
    sleeps: list[float] = []

    def work(conn: Any) -> None:
        conn.execute(
            "UPDATE service_catalog_spec SET name = %s WHERE id = %s", ("a", SPEC_ID)
        )

    with pytest.raises(TmfApiError) as ei:
        make_repo(db, sleeps).run(work)
    assert ei.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert ei.value.reason == "ServiceUnavailable"
    assert db.committed == []
    assert len(db.executed) == 5 and len(sleeps) == 4
    assert max(sleeps) <= 0.4


def test_domain_error_is_not_retried() -> None:
    db = ScriptedDB()

    def work(conn: Any) -> None:
        raise TmfApiError(TmfErrorKind.STATE_CONFLICT, reason="StateConflict")

    with pytest.raises(TmfApiError):
        make_repo(db).run(work)
    assert db.executed == [] and db.committed == []


# -- parameterization ---------------------------------------------------------


def _exercise_everything(conn: ScriptedDB) -> None:
    """Call every work function with hostile values; ignore domain errors."""
    pid, rid = str(uuid.uuid4()), str(uuid.uuid4())
    calls: list[Any] = [
        lambda: repo.load_spec(conn, EVIL),
        lambda: repo.list_specs(
            conn,
            lifecycle_status=EVIL,
            service_role=EVIL,
            family_key=EVIL,
            name=EVIL,
            offset=0,
            limit=10,
        ),
        lambda: repo.create_spec(
            conn,
            family_key=EVIL,
            family_name=EVIL,
            version=None,
            name=EVIL,
            description=EVIL,
            service_role="CFS",
            characteristics=[
                {"name": EVIL, "value_type": "string", "allowed_values": [EVIL]}
            ],
        ),
        lambda: repo.update_spec_content(
            conn, EVIL, name=EVIL, description=EVIL, characteristics=[]
        ),
        lambda: repo.set_spec_lifecycle(conn, EVIL, current=EVIL, new=EVIL),
        lambda: repo.delete_spec(conn, EVIL),
        lambda: repo.list_patterns(
            conn, spec_id=EVIL, lifecycle_status=EVIL, offset=0, limit=1
        ),
        lambda: repo.create_pattern(
            conn,
            spec_id=EVIL,
            name=EVIL,
            description=EVIL,
            dsl_version="1.0",
            step_count=1,
            content={"a": EVIL},
            content_sha256=EVIL,
        ),
        lambda: repo.update_pattern_content(
            conn,
            EVIL,
            name=EVIL,
            description=EVIL,
            content={"a": EVIL},
            dsl_version="1.0",
            step_count=1,
            content_sha256=EVIL,
        ),
        lambda: repo.set_pattern_lifecycle(conn, EVIL, current=EVIL, new=EVIL),
        lambda: repo.delete_pattern(conn, EVIL),
        lambda: repo.attach_pattern(conn, EVIL, EVIL),
        lambda: repo.detach_pattern(conn, EVIL),
        lambda: repo.has_dry_run(conn, EVIL, EVIL),
        lambda: repo.record_dry_run(conn, EVIL, EVIL, EVIL),
        lambda: repo.list_rules(
            conn, product_spec_id=EVIL, lifecycle_status=EVIL, offset=0, limit=1
        ),
        lambda: repo.create_rule(
            conn,
            product_spec_id=EVIL,
            version=None,
            condition_version="1",
            condition=[{"c": EVIL}],
            targets=[
                {
                    "spec_id": EVIL,
                    "service_role": "CFS",
                    "multiplicity": "perItem",
                    "product_link_check": "linked",
                }
            ],
        ),
        lambda: repo.update_rule_content(conn, rid, condition=[], targets=[]),
        lambda: repo.delete_rule(conn, EVIL),
        lambda: repo.activate_rule(conn, rid, pid, [EVIL]),
        lambda: repo.retire_rule(conn, rid, EVIL),
        lambda: repo.find_active_rule(conn, EVIL),
        lambda: repo.rule_referrer_of_spec(conn, EVIL, states=("draft", EVIL)),
        lambda: repo.pattern_referrer(conn, EVIL),
    ]
    for call in calls:
        try:
            call()
        except TmfApiError:
            pass


def test_every_statement_is_parameterized() -> None:
    db = ScriptedDB()
    # selects that "find" rows keep more branches reachable
    db.on("FROM service_catalog_spec WHERE id", [spec_row("draft")])
    db.on("FROM service_catalog_pattern WHERE id", [])
    _exercise_everything(db)
    assert len(db.executed) > 40
    for sql, params in db.executed:
        assert EVIL not in sql, sql
        assert sql.count("%s") == len(params), (sql, params)
        assert "f'" not in sql


def test_no_fstring_sql_with_runtime_values_in_source() -> None:
    from pathlib import Path

    src = Path(repo.__file__).read_text()
    # f-strings are only used to splice the *constant* column lists
    for line in src.splitlines():
        if 'f"SELECT' in line:
            assert "{_" in line and line.count("{") == 1


# -- specs ----------------------------------------------------------------------


def test_list_specs_order_total_and_filter_consistency() -> None:
    db = ScriptedDB()
    db.on("SELECT COUNT(*)", [(7,)])
    db.on(
        "SELECT id, family_key", [spec_row(), spec_row(id=str(uuid.uuid4()), version=2)]
    )
    total, items = repo.list_specs(
        db, lifecycle_status="active", service_role="CFS", offset=5, limit=2
    )
    assert total == 7 and len(items) == 2
    (count_sql, count_params), (list_sql, list_params) = db.executed
    where = " WHERE lifecycle_status = %s AND service_role = %s"
    assert count_sql.endswith(where) and where in list_sql
    assert "ORDER BY created_at, id LIMIT %s OFFSET %s" in list_sql
    assert count_params == ("active", "CFS") and list_params == ("active", "CFS", 2, 5)


def test_list_without_filters_has_no_where() -> None:
    db = ScriptedDB()
    db.on("SELECT COUNT(*)", [(0,)])
    db.on("SELECT id", [])
    assert repo.list_specs(db, offset=0, limit=10) == (0, [])
    assert "WHERE" not in db.executed[0][0] and "WHERE" not in db.executed[1][0]


def test_create_spec_computes_max_plus_one_inside_transaction() -> None:
    db = ScriptedDB()
    db.on("COALESCE(MAX", [(3,)])
    db.on("FROM service_catalog_spec WHERE id", [spec_row(version=4)])
    db.on("FROM service_catalog_characteristic", [])
    out = make_repo(db).run(
        lambda c: repo.create_spec(
            c,
            family_key="fam",
            family_name="Fam",
            version=None,
            name="n",
            description=None,
            service_role="CFS",
            characteristics=[
                {
                    "name": "bw",
                    "value_type": "integer",
                    "required": True,
                    "min_value": 1,
                    "max_value": 5,
                }
            ],
        )
    )
    assert out["version_number"] == 4
    insert = next(
        p for s, p in db.executed if s.startswith("INSERT INTO service_catalog_spec")
    )
    assert insert[3] == 4
    assert db.index_of("COALESCE(MAX") < db.index_of("INSERT INTO service_catalog_spec")
    assert db.rolled_back == [] and len(db.committed) == len(db.executed)


def test_explicit_duplicate_version_is_409_already_processed() -> None:
    db = ScriptedDB()
    db.on("INSERT INTO service_catalog_spec", psycopg.errors.UniqueViolation("dup"))
    with pytest.raises(TmfApiError) as ei:
        make_repo(db).run(
            lambda c: repo.create_spec(
                c,
                family_key="fam",
                family_name="Fam",
                version=2,
                name="n",
                description=None,
                service_role="CFS",
                characteristics=[],
            )
        )
    assert (
        ei.value.kind is TmfErrorKind.STATE_CONFLICT
        and ei.value.reason == "AlreadyProcessed"
    )
    assert db.committed == []


def test_characteristics_are_replaced_in_declared_order() -> None:
    db = ScriptedDB()
    repo.replace_characteristics(
        db,
        SPEC_ID,
        [
            {"name": "b", "value_type": "string", "allowed_values": ["x"]},
            {"name": "a", "value_type": "boolean"},
        ],
    )
    assert db.executed[0][0].startswith("DELETE FROM service_catalog_characteristic")
    inserts = [p for s, p in db.executed if s.startswith("INSERT")]
    assert [p[2] for p in inserts] == [0, 1] and [p[3] for p in inserts] == ["b", "a"]
    assert inserts[0][8] == '["x"]' and inserts[1][8] is None


def test_set_spec_lifecycle_is_compare_and_set() -> None:
    db = ScriptedDB()
    db.on("UPDATE service_catalog_spec", 0)
    with pytest.raises(TmfApiError) as ei:
        repo.set_spec_lifecycle(db, SPEC_ID, current="draft", new="test")
    assert ei.value.reason == "StateConflict"
    sql = db.executed[0][0]
    assert "row_version = row_version + 1" in sql and "AND lifecycle_status = %s" in sql


def test_delete_spec_guards() -> None:
    def setup(status: str, rule: Any = None, pattern: Any = None) -> ScriptedDB:
        db = ScriptedDB()
        db.on("FROM service_catalog_spec WHERE id", [spec_row(status)])
        db.on("FROM service_catalog_rule_target", [rule] if rule else [])
        db.on(
            "FROM service_catalog_pattern WHERE spec_id", [pattern] if pattern else []
        )
        return db

    with pytest.raises(TmfApiError) as ei:
        repo.delete_spec(setup("active"), SPEC_ID)
    assert ei.value.reason == "StateConflict"

    rid = str(uuid.uuid4())
    with pytest.raises(TmfApiError) as ei:
        repo.delete_spec(
            setup("draft", rule=(rid, "active", str(uuid.uuid4()), 2)), SPEC_ID
        )
    assert rid in (ei.value.message or "")

    pid = str(uuid.uuid4())
    with pytest.raises(TmfApiError) as ei:
        repo.delete_spec(setup("test", pattern=(pid, "published")), SPEC_ID)
    assert pid in (ei.value.message or "")

    ok = setup("draft")
    repo.delete_spec(ok, SPEC_ID)
    assert ok.writes() == [
        "DELETE FROM service_catalog_characteristic WHERE spec_id = %s",
        "DELETE FROM service_catalog_spec WHERE id = %s",
    ]

    empty = ScriptedDB()
    empty.on("FROM service_catalog_spec WHERE id", [])
    with pytest.raises(TmfApiError) as ei:
        repo.delete_spec(empty, SPEC_ID)
    assert ei.value.kind is TmfErrorKind.NOT_FOUND


def test_result_helpers_tolerate_plain_rows() -> None:
    assert repo._rows([(1,)]) == [(1,)] and repo._rows(None) == []
    assert repo._rowcount(Result((), 3)) == 3 and repo._rowcount(None) == 0


# -- outbox publish tail: sink-owned shared OutboxBinding (design §D.10) -------


def test_repository_has_no_outbox_mark_copy_and_no_module_level_binding() -> None:
    """Task 2.12 (design §D.10): the repository mark copy is deleted (the
    conditional-mark scenario lives in py-common since task 1.6) and
    service-catalog has no module-level binding — the sink owns its own."""
    assert not hasattr(repo, "mark_outbox_published")
    assert not hasattr(events, "OUTBOX")


def test_outbox_sink_publishes_through_a_sink_owned_shared_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 2.12 (design §D.10): ``OutboxSink`` builds an
    :class:`~galaxy_common.outbox.OutboxBinding` from its constructor-injected
    publisher/provider seams and ``_publish`` delegates the committed row to
    ``binding.publish`` (the lifecycle glue is unchanged)."""
    db = ScriptedDB()
    provider = Provider(db)

    def publisher_factory() -> Publisher | None:
        return None

    captured: list[
        tuple[
            str,
            Callable[[], Publisher | None],
            ConnectionProvider | None,
            list[OutboxRow],
        ]
    ] = []

    def fake_publish(
        self: OutboxBinding,
        rows: Sequence[OutboxRow],
        *,
        provider: ConnectionProvider | None = None,
    ) -> None:
        captured.append((self.table, self.publisher, self.provider_default, list(rows)))

    monkeypatch.setattr(OutboxBinding, "publish", fake_publish)
    sink = events.OutboxSink(publisher=publisher_factory, provider=provider)
    spec = {
        "id": str(uuid.uuid4()),
        "name": "n",
        "version_number": 1,
        "family_name": "n",
        "service_role": "CFS",
        "lifecycle_status": "test",
    }
    sink.spec_transition(db, spec, "draft")
    sink.committed()
    assert len(captured) == 1
    table, bound_publisher, bound_provider, rows = captured[0]
    assert table == events.OUTBOX_TABLE == "service_catalog_outbox"
    assert bound_publisher is publisher_factory and bound_provider is provider
    assert len(rows) == 1
    assert rows[0].id == rows[0].envelope["id"]
    assert rows[0].envelope["subject"] == spec["id"]


# -- composed-statement goldens (design §E.3; task 3.7) -----------------------

_SPEC_COLUMNS_TEXT = (
    "id, family_key, family_name, version_number, name, description, "
    "service_role, lifecycle_status, fulfillment_pattern_id, row_version, "
    "created_at, updated_at, environment, valid_from, valid_to"
)
_CHAR_COLUMNS_TEXT = "name, value_type, required, min_value, max_value, allowed_values"
_PATTERN_COLUMNS_TEXT = (
    "id, spec_id, version_number, name, description, lifecycle_status, "
    "dsl_version, step_count, content, content_sha256, row_version, "
    "created_at, updated_at"
)
_RULE_COLUMNS_TEXT = (
    "id, product_spec_id, version_number, lifecycle_status, "
    "condition_version, condition, row_version, created_at, updated_at, "
    "environment"
)
_TARGET_COLUMNS_TEXT = (
    "spec_id, service_role, multiplicity, mappings, product_link_check"
)
_AUDIT_COLUMNS_TEXT = (
    "id, entity_type, entity_id, action, actor_id, actor_type, environment, "
    "correlation_id, old_values, new_values, context, recorded_at"
)


def test_column_constants_are_tuples_with_the_legacy_column_text() -> None:
    """Task 3.7 (design §E.1(a)): the column-list constants are tuples of
    column names whose ``", "`` join is byte-identical to the legacy text."""
    for name, expected in (
        ("_SPEC_COLUMNS", _SPEC_COLUMNS_TEXT),
        ("_CHAR_COLUMNS", _CHAR_COLUMNS_TEXT),
        ("_PATTERN_COLUMNS", _PATTERN_COLUMNS_TEXT),
        ("_RULE_COLUMNS", _RULE_COLUMNS_TEXT),
        ("_TARGET_COLUMNS", _TARGET_COLUMNS_TEXT),
        ("_AUDIT_COLUMNS", _AUDIT_COLUMNS_TEXT),
    ):
        assert getattr(repo, name) == tuple(expected.split(", "))


def test_migrated_select_constants_are_byte_identical() -> None:
    """Task 3.7 (design §E.3): every migrated constant's generated SQL equals
    the text captured before the migration."""
    assert repo._SELECT_SPEC == (
        f"SELECT {_SPEC_COLUMNS_TEXT} FROM service_catalog_spec WHERE id = %s"
    )
    assert repo._SPEC_LIST == f"SELECT {_SPEC_COLUMNS_TEXT} FROM service_catalog_spec"
    assert repo._SPEC_COUNT == "SELECT COUNT(*) FROM service_catalog_spec"
    assert repo._SELECT_CHARS == (
        f"SELECT {_CHAR_COLUMNS_TEXT} FROM service_catalog_characteristic "
        "WHERE spec_id = %s ORDER BY position"
    )
    assert repo._SELECT_PATTERN == (
        f"SELECT {_PATTERN_COLUMNS_TEXT} FROM service_catalog_pattern WHERE id = %s"
    )
    assert repo._PATTERN_LIST == (
        f"SELECT {_PATTERN_COLUMNS_TEXT} FROM service_catalog_pattern"
    )
    assert repo._PATTERN_COUNT == "SELECT COUNT(*) FROM service_catalog_pattern"
    assert repo._SELECT_RULE == (
        f"SELECT {_RULE_COLUMNS_TEXT} FROM service_catalog_rule WHERE id = %s"
    )
    assert repo._RULE_LIST == f"SELECT {_RULE_COLUMNS_TEXT} FROM service_catalog_rule"
    assert repo._RULE_COUNT == "SELECT COUNT(*) FROM service_catalog_rule"
    assert repo._SELECT_TARGETS == (
        f"SELECT {_TARGET_COLUMNS_TEXT} FROM service_catalog_rule_target "
        "WHERE rule_id = %s ORDER BY position"
    )
    assert repo._AUDIT_SELECT_BY_ID == (
        f"SELECT {_AUDIT_COLUMNS_TEXT} FROM service_catalog_audit_record WHERE id = %s"
    )


def test_paged_list_statements_are_byte_identical() -> None:
    """Task 3.7 (design §E.1(b), §E.3): the paged list statements composed by
    ``count_from`` + ``select_from(..., limit_offset=True)`` match the text
    captured before the migration (filtered and unfiltered)."""
    db = ScriptedDB()
    db.on("SELECT COUNT(*)", [(0,)])
    db.on("SELECT id", [])
    repo.list_specs(
        db, lifecycle_status="active", service_role="CFS", offset=5, limit=2
    )
    assert db.executed == [
        (
            (
                "SELECT COUNT(*) FROM service_catalog_spec "
                "WHERE lifecycle_status = %s AND service_role = %s"
            ),
            ("active", "CFS"),
        ),
        (
            (
                f"SELECT {_SPEC_COLUMNS_TEXT} FROM service_catalog_spec "
                "WHERE lifecycle_status = %s AND service_role = %s "
                "ORDER BY created_at, id LIMIT %s OFFSET %s"
            ),
            ("active", "CFS", 2, 5),
        ),
    ]

    unfiltered = ScriptedDB()
    unfiltered.on("SELECT COUNT(*)", [(0,)])
    unfiltered.on("SELECT id", [])
    repo.list_specs(unfiltered, offset=0, limit=10)
    assert unfiltered.executed == [
        ("SELECT COUNT(*) FROM service_catalog_spec", ()),
        (
            (
                f"SELECT {_SPEC_COLUMNS_TEXT} FROM service_catalog_spec "
                "ORDER BY created_at, id LIMIT %s OFFSET %s"
            ),
            (10, 0),
        ),
    ]

    patterns = ScriptedDB()
    patterns.on("SELECT COUNT(*)", [(0,)])
    patterns.on("SELECT id", [])
    repo.list_patterns(
        patterns, spec_id="s", lifecycle_status="published", offset=1, limit=3
    )
    assert patterns.executed == [
        (
            (
                "SELECT COUNT(*) FROM service_catalog_pattern "
                "WHERE spec_id = %s AND lifecycle_status = %s"
            ),
            ("s", "published"),
        ),
        (
            (
                f"SELECT {_PATTERN_COLUMNS_TEXT} FROM service_catalog_pattern "
                "WHERE spec_id = %s AND lifecycle_status = %s "
                "ORDER BY created_at, id LIMIT %s OFFSET %s"
            ),
            ("s", "published", 3, 1),
        ),
    ]

    rules = ScriptedDB()
    rules.on("SELECT COUNT(*)", [(0,)])
    rules.on("SELECT id", [])
    repo.list_rules(
        rules,
        product_spec_id="p",
        lifecycle_status="draft",
        environment="dev",
        offset=1,
        limit=3,
    )
    assert rules.executed == [
        (
            (
                "SELECT COUNT(*) FROM service_catalog_rule "
                "WHERE product_spec_id = %s AND lifecycle_status = %s "
                "AND environment = %s"
            ),
            ("p", "draft", "dev"),
        ),
        (
            (
                f"SELECT {_RULE_COLUMNS_TEXT} FROM service_catalog_rule "
                "WHERE product_spec_id = %s AND lifecycle_status = %s "
                "AND environment = %s "
                "ORDER BY created_at, id LIMIT %s OFFSET %s"
            ),
            ("p", "draft", "dev", 3, 1),
        ),
    ]

    audit = ScriptedDB()
    audit.on("SELECT COUNT(*)", [(0,)])
    audit.on("SELECT id", [])
    repo.list_audit_records(
        audit,
        entity_id="e",
        entity_type="t",
        action="a",
        actor_id="u",
        environment="dev",
        offset=1,
        limit=3,
    )
    assert audit.executed == [
        (
            (
                "SELECT COUNT(*) FROM service_catalog_audit_record "
                "WHERE entity_id = %s AND entity_type = %s AND action = %s "
                "AND actor_id = %s AND environment = %s"
            ),
            ("e", "t", "a", "u", "dev"),
        ),
        (
            (
                f"SELECT {_AUDIT_COLUMNS_TEXT} FROM service_catalog_audit_record "
                "WHERE entity_id = %s AND entity_type = %s AND action = %s "
                "AND actor_id = %s AND environment = %s "
                "ORDER BY recorded_at DESC LIMIT %s OFFSET %s"
            ),
            ("e", "t", "a", "u", "dev", 3, 1),
        ),
    ]

    audit_unfiltered = ScriptedDB()
    audit_unfiltered.on("SELECT COUNT(*)", [(0,)])
    audit_unfiltered.on("SELECT id", [])
    repo.list_audit_records(
        audit_unfiltered,
        entity_id=None,
        entity_type=None,
        action=None,
        actor_id=None,
        environment=None,
        offset=0,
        limit=2,
    )
    assert audit_unfiltered.executed == [
        ("SELECT COUNT(*) FROM service_catalog_audit_record", ()),
        (
            (
                f"SELECT {_AUDIT_COLUMNS_TEXT} FROM service_catalog_audit_record "
                "ORDER BY recorded_at DESC LIMIT %s OFFSET %s"
            ),
            (2, 0),
        ),
    ]


def _flagged_sql_constructions(source: str) -> list[tuple[int, str]]:
    """The §F.1 SQL-shape approximation over construction nodes in a source."""
    import ast
    import re

    sql_shape = re.compile(
        r"SELECT\b|INSERT\s+INTO|DELETE\s+FROM|UPDATE\s+\S+\s+SET|ORDER\s+BY|WHERE"
    )
    tree = ast.parse(source)
    consts: dict[str, str] = {}
    for node in tree.body:
        val: ast.expr | None = None
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            val = node.value
            targets = list(node.targets)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            val = node.value
            targets = [node.target]
        if isinstance(val, ast.Constant) and isinstance(val.value, str):
            for target in targets:
                if isinstance(target, ast.Name):
                    consts[target.id] = val.value

    def is_static(node: ast.AST) -> bool:
        if isinstance(node, ast.Constant):
            return isinstance(node.value, str)
        if isinstance(node, ast.Name):
            return node.id in consts
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return is_static(node.left) and is_static(node.right)
        return False

    def text_of(node: ast.AST) -> str:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return consts.get(node.id, "<dyn>")
        if isinstance(node, ast.JoinedStr):
            return "".join(
                v.value
                if isinstance(v, ast.Constant) and isinstance(v.value, str)
                else "<dyn>"
                for v in node.values
            )
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return text_of(node.left) + text_of(node.right)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
            return text_of(node.left) + "<dyn>"
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "format":
                return text_of(node.func.value) + "<dyn>"
            if node.func.attr == "join":
                return "<dyn>"
        return "<dyn>"

    found: list[tuple[int, str]] = []

    def walk(node: ast.AST) -> None:
        kind: str | None = None
        if isinstance(node, ast.JoinedStr):
            kind = "f-string"
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            if is_static(node):
                return  # statically-constant concatenation stays unflagged (§E.1(f))
            kind = "concatenation"
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
            kind = "percent-format"
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("format", "join")
        ):
            kind = f".{node.func.attr}"
        if kind is not None and sql_shape.search(text_of(node)):
            found.append((getattr(node, "lineno", 0), kind))
            return
        for child in ast.iter_child_nodes(node):
            walk(child)

    walk(tree)
    return found


def test_repository_composes_all_sql_through_validated_helpers() -> None:
    """Task 3.7 (design §E.1(a)/(b), §F.1.5): the repository carries no
    f-string or dynamically-concatenated SQL construction — every statement is
    composed through the validated ``galaxy_common.db`` helpers (or a fixed
    literal). Its mixed-case error-message f-strings are not SQL-shaped and
    stay unflagged."""
    from pathlib import Path

    source = Path(repo.__file__).read_text()
    assert _flagged_sql_constructions(source) == []
