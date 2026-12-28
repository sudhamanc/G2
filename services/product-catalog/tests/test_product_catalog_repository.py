"""Unit tests for the repository SQL work functions (task 3.4).

Driven against the in-memory :class:`fakedb.FakeDSQL` (no AWS). Proves:

- every statement is **parameterized** — caller values never reach the SQL
  text (threat-model T-6);
- the ``fields=`` selection is a **post-query projection** that never reaches
  the SQL text (asserted in the handler tests — the repository has no
  ``fields`` parameter at all);
- the delete-guard branches: active → 409, referenced → 409 (still readable),
  unreferenced draft → deleted then 404;
- version creation: server-assigned ``max+1`` inside the transaction, explicit
  version honoured, ``UNIQUE`` violation surfaced for the 409 mapping.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

import psycopg
import pytest
from galaxy_common.db import ConnectionProvider
from galaxy_common.events import OutboxRow
from galaxy_common.outbox import OutboxBinding
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from product_catalog_fakedb import FakeDSQL

from product_catalog import deps, events, repository

_SPEC = "product_specification"
_CHAR = "product_characteristic"
_LINK = "product_service_link"
_USAGE = "product_spec_usage"


def _seed_spec(conn: FakeDSQL, **overrides: object) -> str:
    spec_id = str(uuid.uuid4())
    row: dict[str, object] = {
        "id": spec_id,
        "family_key": "family-a",
        "family_name": "Family A",
        "version_number": 1,
        "name": "Spec A",
        "description": None,
        "lifecycle_status": "draft",
        "created_at": "2026-12-05T10:00:00+00:00",
        "updated_at": "2026-12-05T10:00:00+00:00",
    }
    row.update(overrides)
    conn.seed(_SPEC, [row])
    return spec_id


# --------------------------------------------------------------------------
# Create
# --------------------------------------------------------------------------


def test_create_assigns_version_one_for_new_family() -> None:
    conn = FakeDSQL()
    spec = repository.create_specification(
        conn,
        family_key="family-a",
        family_name="Family A",
        version=None,
        name="Spec A",
        description=None,
        characteristics=[],
        service_links=[],
    )
    assert spec["version"] == 1
    assert spec["lifecycle_status"] == "draft"


def test_create_assigns_max_plus_one_within_family() -> None:
    conn = FakeDSQL()
    _seed_spec(conn, family_key="family-a", version_number=1)
    _seed_spec(conn, family_key="family-a", version_number=2)
    spec = repository.create_specification(
        conn,
        family_key="family-a",
        family_name="Family A",
        version=None,
        name="Spec A v3",
        description=None,
        characteristics=[],
        service_links=[],
    )
    assert spec["version"] == 3


def test_create_honours_explicit_version() -> None:
    conn = FakeDSQL()
    spec = repository.create_specification(
        conn,
        family_key="family-a",
        family_name="Family A",
        version=7,
        name="Spec A",
        description=None,
        characteristics=[],
        service_links=[],
    )
    assert spec["version"] == 7


def test_create_unique_violation_surfaces_for_409_mapping() -> None:
    conn = FakeDSQL()
    _seed_spec(conn, family_key="family-a", version_number=2)
    # The fake raises UniqueViolation for any statement containing this
    # fragment — the spec INSERT is the conflicting statement here.
    conn._unique_violation_on = "INSERT INTO product_specification"
    with pytest.raises(psycopg.errors.UniqueViolation):
        repository.create_specification(
            conn,
            family_key="family-a",
            family_name="Family A",
            version=2,  # explicit conflict
            name="Spec A",
            description=None,
            characteristics=[],
            service_links=[],
        )


def test_create_inserts_characteristics_and_links() -> None:
    conn = FakeDSQL()
    spec = repository.create_specification(
        conn,
        family_key="family-a",
        family_name="Family A",
        version=None,
        name="Spec A",
        description="desc",
        characteristics=[
            {
                "name": "bandwidthMbps",
                "valueType": "integer",
                "required": True,
                "cardinality": {"min": 1, "max": 1},
                "constraints": {"minValue": 10, "maxValue": 1000},
            }
        ],
        service_links=[{"serviceSpecification": {"id": "ss-1"}, "role": "CFS"}],
    )
    assert len(conn.tables[_CHAR]) == 1
    assert len(conn.tables[_LINK]) == 1
    loaded = repository.load_specification(conn, spec["id"])
    assert loaded is not None
    assert loaded["characteristics"][0]["name"] == "bandwidthMbps"
    assert loaded["characteristics"][0]["constraints"]["minValue"] == 10
    assert loaded["service_links"][0]["role"] == "CFS"


# --------------------------------------------------------------------------
# Read
# --------------------------------------------------------------------------


def test_load_specification_returns_none_for_unknown_id() -> None:
    conn = FakeDSQL()
    assert repository.load_specification(conn, str(uuid.uuid4())) is None


def test_list_specifications_filters_and_pages() -> None:
    conn = FakeDSQL()
    _seed_spec(conn, name="A", lifecycle_status="draft")
    _seed_spec(conn, name="B", lifecycle_status="test")
    _seed_spec(conn, name="C", lifecycle_status="draft")

    total, specs = repository.list_specifications(
        conn, lifecycle_status="draft", name=None, environment=None, offset=0, limit=10
    )
    assert total == 2
    assert {s["name"] for s in specs} == {"A", "C"}

    total, specs = repository.list_specifications(
        conn, lifecycle_status=None, name="B", environment=None, offset=0, limit=10
    )
    assert total == 1
    assert specs[0]["name"] == "B"

    total, specs = repository.list_specifications(
        conn, lifecycle_status=None, name=None, environment=None, offset=1, limit=1
    )
    assert total == 3
    assert len(specs) == 1


def test_list_does_not_expose_family_key() -> None:
    conn = FakeDSQL()
    _seed_spec(conn)
    _total, specs = repository.list_specifications(
        conn, lifecycle_status=None, name=None, environment=None, offset=0, limit=10
    )
    assert "family_key" not in specs[0]


# --------------------------------------------------------------------------
# Update
# --------------------------------------------------------------------------


def test_update_lifecycle_status() -> None:
    conn = FakeDSQL()
    spec_id = _seed_spec(conn, lifecycle_status="draft")
    repository.update_lifecycle_status(conn, spec_id, "test")
    row = conn.tables[_SPEC][0]
    assert row["lifecycle_status"] == "test"


def test_update_content_replaces_children_wholesale() -> None:
    conn = FakeDSQL()
    spec_id = _seed_spec(conn, lifecycle_status="draft")
    repository.create_specification(
        conn,
        family_key="other",
        family_name="Other",
        version=None,
        name="Other",
        description=None,
        characteristics=[],
        service_links=[],
    )
    # Seed an existing characteristic + link on the target spec.
    conn.seed(
        _CHAR,
        [
            {
                "id": str(uuid.uuid4()),
                "specification_id": spec_id,
                "name": "old",
                "value_type": "string",
                "required": False,
                "min_cardinality": 0,
                "max_cardinality": 1,
                "value_constraints": {},
            }
        ],
    )
    repository.update_specification_content(
        conn,
        spec_id,
        name="Renamed",
        description=None,
        characteristics=[{"name": "new", "valueType": "integer"}],
        service_links=None,
    )
    row = next(r for r in conn.tables[_SPEC] if r["id"] == spec_id)
    assert row["name"] == "Renamed"
    chars = [c for c in conn.tables[_CHAR] if c["specification_id"] == spec_id]
    assert [c["name"] for c in chars] == ["new"]


# --------------------------------------------------------------------------
# Delete guard (design §3.4)
# --------------------------------------------------------------------------


def test_delete_unknown_spec_raises_404() -> None:
    conn = FakeDSQL()
    with pytest.raises(TmfApiError) as exc_info:
        repository.delete_specification(conn, str(uuid.uuid4()))
    assert exc_info.value.kind == TmfErrorKind.NOT_FOUND


def test_delete_active_spec_raises_409() -> None:
    conn = FakeDSQL()
    spec_id = _seed_spec(conn, lifecycle_status="active")
    with pytest.raises(TmfApiError) as exc_info:
        repository.delete_specification(conn, spec_id)
    assert exc_info.value.kind == TmfErrorKind.STATE_CONFLICT
    # Still present.
    assert repository.load_specification(conn, spec_id) is not None


def test_delete_referenced_spec_raises_409_and_stays_readable() -> None:
    conn = FakeDSQL()
    spec_id = _seed_spec(conn, lifecycle_status="draft")
    conn.seed(
        _USAGE,
        [
            {
                "id": str(uuid.uuid4()),
                "specification_id": spec_id,
                "consumer_component": "product-ordering",
                "external_ref": "order-1",
            }
        ],
    )
    with pytest.raises(TmfApiError) as exc_info:
        repository.delete_specification(conn, spec_id)
    assert exc_info.value.kind == TmfErrorKind.STATE_CONFLICT
    assert repository.load_specification(conn, spec_id) is not None


def test_delete_unreferenced_draft_succeeds_then_404() -> None:
    conn = FakeDSQL()
    spec_id = _seed_spec(conn, lifecycle_status="draft")
    repository.delete_specification(conn, spec_id)
    assert repository.load_specification(conn, spec_id) is None


def test_delete_removes_children_explicitly() -> None:
    conn = FakeDSQL()
    spec_id = _seed_spec(conn, lifecycle_status="draft")
    conn.seed(
        _CHAR,
        [
            {
                "id": str(uuid.uuid4()),
                "specification_id": spec_id,
                "name": "c",
                "value_type": "string",
                "required": False,
                "min_cardinality": 0,
                "max_cardinality": 1,
                "value_constraints": {},
            }
        ],
    )
    conn.seed(
        _LINK,
        [
            {
                "id": str(uuid.uuid4()),
                "specification_id": spec_id,
                "service_specification_id": "ss-1",
                "service_specification_href": None,
                "role": "CFS",
                "created_at": "2026-12-05T10:00:00+00:00",
            }
        ],
    )
    repository.delete_specification(conn, spec_id)
    assert [c for c in conn.tables[_CHAR] if c["specification_id"] == spec_id] == []
    assert [c for c in conn.tables[_LINK] if c["specification_id"] == spec_id] == []


# --------------------------------------------------------------------------
# Parameterization (threat-model T-6)
# --------------------------------------------------------------------------


def test_all_statements_are_parameterized() -> None:
    """No caller value ever reaches the SQL text: every executed statement is
    a fixed literal with ``%s`` placeholders, and the values travel as params."""
    conn = FakeDSQL()
    spec_id = _seed_spec(conn, name="EVIL'; DROP TABLE--")
    repository.list_specifications(
        conn,
        lifecycle_status="draft",
        name="EVIL'; DROP TABLE--",
        environment=None,
        offset=0,
        limit=10,
    )
    repository.update_lifecycle_status(conn, spec_id, "test")
    repository.delete_specification(conn, spec_id)
    for sql, params in conn.executed:
        # The SQL text contains no quoted literal values from the caller.
        assert "EVIL" not in sql
        assert "DROP TABLE" not in sql
        # Placeholders are %s (psycopg style), never inline values.
        if params:
            assert "%s" in sql


def test_publish_state_change_uses_the_shared_outbox_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 2.9 (design §D row 8): the single-row deviant publishes through the
    shared :class:`~galaxy_common.outbox.OutboxBinding` bound to the component
    table with the ``deps`` publisher factory, and the duplicated repository
    mark copy is gone (the conditional-mark scenario lives in py-common since
    task 1.6)."""
    binding = getattr(events, "OUTBOX", None)
    assert isinstance(binding, OutboxBinding), "no shared OUTBOX binding"
    assert binding.table == events.OUTBOX_TABLE == "product_catalog_outbox"
    assert binding.publisher is deps.get_publisher
    assert not hasattr(repository, "mark_outbox_published")

    captured: list[tuple[list[OutboxRow], ConnectionProvider | None]] = []

    def fake_publish(
        self: OutboxBinding,
        rows: Sequence[OutboxRow],
        *,
        provider: ConnectionProvider | None = None,
    ) -> None:
        captured.append((list(rows), provider))

    monkeypatch.setattr(OutboxBinding, "publish", fake_publish)
    row = OutboxRow(id="row-1", envelope={"id": "row-1"})
    events.publish_state_change(row, provider=None)
    assert captured == [([row], None)]


def test_update_content_with_name_and_description() -> None:
    conn = FakeDSQL()
    spec_id = _seed_spec(conn, lifecycle_status="draft")
    repository.update_specification_content(
        conn,
        spec_id,
        name="New Name",
        description="New Desc",
        characteristics=None,
        service_links=None,
    )
    row = next(r for r in conn.tables[_SPEC] if r["id"] == spec_id)
    assert row["name"] == "New Name"
    assert row["description"] == "New Desc"


def test_update_content_children_only_touches_updated_at() -> None:
    conn = FakeDSQL()
    spec_id = _seed_spec(conn, lifecycle_status="draft")
    repository.update_specification_content(
        conn,
        spec_id,
        name=None,
        description=None,
        characteristics=[{"name": "c", "valueType": "string"}],
        service_links=None,
    )
    row = next(r for r in conn.tables[_SPEC] if r["id"] == spec_id)
    # name/description unchanged; only the child set was replaced.
    assert row["name"] == "Spec A"
    assert [
        c["name"] for c in conn.tables[_CHAR] if c["specification_id"] == spec_id
    ] == ["c"]


def test_update_content_replaces_service_links_wholesale() -> None:
    conn = FakeDSQL()
    spec_id = _seed_spec(conn, lifecycle_status="draft")
    conn.seed(
        _LINK,
        [
            {
                "id": str(uuid.uuid4()),
                "specification_id": spec_id,
                "service_specification_id": "old-ss",
                "service_specification_href": None,
                "role": "CFS",
                "created_at": "2026-12-05T10:00:00+00:00",
            }
        ],
    )
    repository.update_specification_content(
        conn,
        spec_id,
        name=None,
        description=None,
        characteristics=None,
        service_links=[{"serviceSpecification": {"id": "new-ss"}, "role": "RFS"}],
    )
    links = [c for c in conn.tables[_LINK] if c["specification_id"] == spec_id]
    assert [c["service_specification_id"] for c in links] == ["new-ss"]
    assert links[0]["role"] == "RFS"


def test_load_specification_reads_link_href() -> None:
    conn = FakeDSQL()
    spec_id = _seed_spec(conn, lifecycle_status="draft")
    conn.seed(
        _LINK,
        [
            {
                "id": str(uuid.uuid4()),
                "specification_id": spec_id,
                "service_specification_id": None,
                "service_specification_href": "https://example.com/ss/1",
                "role": "RFS",
                "created_at": "2026-12-05T10:00:00+00:00",
            }
        ],
    )
    loaded = repository.load_specification(conn, spec_id)
    assert loaded is not None
    link = loaded["service_links"][0]
    assert link["serviceSpecification"]["href"] == "https://example.com/ss/1"
    assert "id" not in link["serviceSpecification"]


# --------------------------------------------------------------------------
# Composed-statement goldens (task 3.1, design §E.1(a)/(b), §E.3)
# --------------------------------------------------------------------------
# Captured before the migration from the pre-migration constants / executed
# SQL; exact string equality is the byte-identity proof and the regression
# pin that the helper composition regenerates the same text.

_SPEC_SELECT_BY_ID_SQL = (
    "SELECT id, family_key, family_name, version_number, name, description, "
    "lifecycle_status, environment, valid_from, valid_to, created_at, updated_at "
    "FROM product_specification WHERE id = %s"
)
_SPEC_LIST_NO_FILTER_SQL = (
    "SELECT id, family_key, family_name, version_number, name, description, "
    "lifecycle_status, environment, valid_from, valid_to, created_at, updated_at "
    "FROM product_specification ORDER BY created_at LIMIT %s OFFSET %s"
)
_SPEC_COUNT_FILTERED_SQL = (
    "SELECT COUNT(*) FROM product_specification "
    "WHERE lifecycle_status = %s AND name = %s AND environment = %s"
)
_SPEC_LIST_FILTERED_SQL = (
    "SELECT id, family_key, family_name, version_number, name, description, "
    "lifecycle_status, environment, valid_from, valid_to, created_at, updated_at "
    "FROM product_specification "
    "WHERE lifecycle_status = %s AND name = %s AND environment = %s "
    "ORDER BY created_at LIMIT %s OFFSET %s"
)
_AUDIT_TABLE = "product_catalog_audit_record"
_AUDIT_SELECT_BASE_SQL = (
    "SELECT id, entity_type, entity_id, action, actor_id, actor_type, environment, "
    "correlation_id, old_values, new_values, context, recorded_at "
    "FROM product_catalog_audit_record"
)
_AUDIT_SELECT_BY_ID_SQL = (
    "SELECT id, entity_type, entity_id, action, actor_id, actor_type, environment, "
    "correlation_id, old_values, new_values, context, recorded_at "
    "FROM product_catalog_audit_record WHERE id = %s"
)
_AUDIT_LIST_NO_FILTER_SQL = (
    "SELECT id, entity_type, entity_id, action, actor_id, actor_type, environment, "
    "correlation_id, old_values, new_values, context, recorded_at "
    "FROM product_catalog_audit_record ORDER BY recorded_at DESC LIMIT %s OFFSET %s"
)
_AUDIT_COUNT_FILTERED_SQL = (
    "SELECT COUNT(*) FROM product_catalog_audit_record "
    "WHERE entity_id = %s AND entity_type = %s AND action = %s AND actor_id = %s "
    "AND environment = %s"
)
_AUDIT_LIST_FILTERED_SQL = (
    "SELECT id, entity_type, entity_id, action, actor_id, actor_type, environment, "
    "correlation_id, old_values, new_values, context, recorded_at "
    "FROM product_catalog_audit_record "
    "WHERE entity_id = %s AND entity_type = %s AND action = %s AND actor_id = %s "
    "AND environment = %s ORDER BY recorded_at DESC LIMIT %s OFFSET %s"
)


def test_select_spec_by_id_golden() -> None:
    assert repository._SELECT_SPEC_BY_ID == _SPEC_SELECT_BY_ID_SQL


def test_audit_select_goldens() -> None:
    assert repository._AUDIT_SELECT_BASE == _AUDIT_SELECT_BASE_SQL
    assert repository._AUDIT_SELECT_BY_ID == _AUDIT_SELECT_BY_ID_SQL


def test_list_specifications_paged_sql_goldens() -> None:
    conn = FakeDSQL()
    repository.list_specifications(
        conn,
        lifecycle_status=None,
        name=None,
        environment=None,
        offset=5,
        limit=20,
    )
    assert [sql for sql, _params in conn.executed] == [
        "SELECT COUNT(*) FROM product_specification",
        _SPEC_LIST_NO_FILTER_SQL,
    ]
    assert conn.executed[0][1] == ()
    assert conn.executed[1][1] == (20, 5)

    conn = FakeDSQL()
    repository.list_specifications(
        conn,
        lifecycle_status="draft",
        name="A",
        environment="dev",
        offset=0,
        limit=10,
    )
    assert [sql for sql, _params in conn.executed] == [
        _SPEC_COUNT_FILTERED_SQL,
        _SPEC_LIST_FILTERED_SQL,
    ]
    assert conn.executed[0][1] == ("draft", "A", "dev")
    assert conn.executed[1][1] == ("draft", "A", "dev", 10, 0)


def test_list_audit_records_paged_sql_goldens() -> None:
    conn = FakeDSQL()
    repository.list_audit_records(
        conn,
        entity_id=None,
        entity_type=None,
        action=None,
        actor_id=None,
        environment=None,
        offset=0,
        limit=5,
    )
    assert [sql for sql, _params in conn.executed] == [
        "SELECT COUNT(*) FROM product_catalog_audit_record",
        _AUDIT_LIST_NO_FILTER_SQL,
    ]
    assert conn.executed[1][1] == (5, 0)

    conn = FakeDSQL()
    repository.list_audit_records(
        conn,
        entity_id="e1",
        entity_type="ProductSpecification",
        action="create",
        actor_id="a1",
        environment="dev",
        offset=10,
        limit=50,
    )
    assert [sql for sql, _params in conn.executed] == [
        _AUDIT_COUNT_FILTERED_SQL,
        _AUDIT_LIST_FILTERED_SQL,
    ]
    assert conn.executed[0][1] == ("e1", "ProductSpecification", "create", "a1", "dev")
    assert conn.executed[1][1] == (
        "e1",
        "ProductSpecification",
        "create",
        "a1",
        "dev",
        50,
        10,
    )


def test_repository_composes_sql_through_validated_helpers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task 3.1 (design §E.1(a)/(b) / ADR-0033): the repository's SELECTs and
    paged queries are composed by the validated ``galaxy_common.db`` helpers —
    no hand-built f-string/concatenation SQL reaches the executor."""
    real_select = getattr(repository, "select_from", None)
    real_count = getattr(repository, "count_from", None)
    assert callable(real_select), "repository does not compose via select_from"
    assert callable(real_count), "repository does not compose via count_from"

    select_calls: list[
        tuple[
            tuple[str, ...],
            str,
            tuple[str, ...],
            tuple[str, ...],
            bool,
        ]
    ] = []
    count_calls: list[tuple[str, tuple[str, ...]]] = []

    def spy_select(
        columns: Sequence[str],
        table: str,
        *,
        where: Sequence[str] | None = None,
        order_by: Sequence[str] | None = None,
        limit_offset: bool = False,
    ) -> str:
        select_calls.append(
            (
                tuple(columns),
                table,
                tuple(where or ()),
                tuple(order_by or ()),
                limit_offset,
            )
        )
        return real_select(
            columns,
            table,
            where=where,
            order_by=order_by,
            limit_offset=limit_offset,
        )

    def spy_count(table: str, *, where: Sequence[str] | None = None) -> str:
        count_calls.append((table, tuple(where or ())))
        return real_count(table, where=where)

    monkeypatch.setattr(repository, "select_from", spy_select)
    monkeypatch.setattr(repository, "count_from", spy_count)

    conn = FakeDSQL()
    repository.list_specifications(
        conn,
        lifecycle_status="draft",
        name=None,
        environment="dev",
        offset=0,
        limit=10,
    )
    repository.list_audit_records(
        conn,
        entity_id="e1",
        entity_type=None,
        action=None,
        actor_id=None,
        environment=None,
        offset=0,
        limit=5,
    )

    assert count_calls == [
        (_SPEC, ("lifecycle_status = %s", "environment = %s")),
        (_AUDIT_TABLE, ("entity_id = %s",)),
    ]
    assert select_calls == [
        (
            tuple(repository._SPEC_COLUMNS),
            _SPEC,
            ("lifecycle_status = %s", "environment = %s"),
            ("created_at",),
            True,
        ),
        (
            tuple(repository._AUDIT_COLUMNS),
            _AUDIT_TABLE,
            ("entity_id = %s",),
            ("recorded_at DESC",),
            True,
        ),
    ]
