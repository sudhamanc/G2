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

import psycopg
import pytest
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from product_catalog_fakedb import FakeDSQL

from product_catalog import repository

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


def test_mark_outbox_published_is_conditional() -> None:
    conn = FakeDSQL()
    repository.mark_outbox_published(conn, "row-1")
    sql, params = conn.executed[-1]
    assert "published_at IS NULL" in sql
    assert params == ("row-1",)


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
