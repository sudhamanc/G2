"""Unit tests for the document repository (task 3.3 — design › Data model /
OCC): find-or-create header by identity, the OCC-conditional version bump, the
immutable version-row insert, and the two versioning-invariant guarantees the
task pins — concurrent same-identity uploads yield exactly one header and
versions 1+2, and a duplicate version insert fails instead of overwriting.

The in-memory FakeDSQL does not enforce unique constraints or foreign keys, so
the race is modelled with the delivered ``arm_race_once`` lost-race hook and the
duplicate-version failure with the ``_unique_violation_on`` hook (the real
enforcement is DSQL's, declared in migration 0066 and proven in
``test_migrations``).
"""

from __future__ import annotations

import uuid
from typing import Any

import psycopg.errors
import pytest
from galaxy_common import db

from project_management import projection, repository

PROJ = "11111111-1111-4111-8111-111111111111"
NAME_KEY = "sow-2027"
DOC_TYPE = "sow"
SCOPE = "project"


def _header_row(document_id: str, *, current_version: int = 1) -> dict[str, Any]:
    return {
        "id": document_id,
        "name": "SOW-2027",
        "name_key": NAME_KEY,
        "description": None,
        "document_type": DOC_TYPE,
        "customer_project_id": PROJ,
        "site_id": None,
        "order_id": None,
        "scope_key": SCOPE,
        "current_version": current_version,
        "created_by": "pm-1",
    }


def _attach(
    conn: Any,
    *,
    new_document_id: str,
    name: str = "SOW-2027",
    description: str | None = None,
    author: str = "pm-1",
    file_name: str = "sow.pdf",
    mime: str = "application/pdf",
    size: int = 100,
) -> tuple[str, int]:
    """The confirm transaction's find-or-create + bump + version-insert logic
    (the repository primitives the handler orchestrates)."""
    header = repository.get_document_header_by_identity(
        conn,
        name_key=NAME_KEY,
        document_type=DOC_TYPE,
        customer_project_id=PROJ,
        scope_key=SCOPE,
    )
    if header is not None:
        document_id = str(header["id"])
        expected = int(header["current_version"])
        new_version = expected + 1
        bumped = repository.bump_document_header(
            conn,
            document_id=document_id,
            expected_version=expected,
            name=name,
            description=description,
        )
        if not bumped:
            raise psycopg.errors.SerializationFailure("document header conflict")
    else:
        document_id = new_document_id
        new_version = 1
        repository.insert_document_header(
            conn,
            document_id=document_id,
            name=name,
            name_key=NAME_KEY,
            description=description,
            document_type=DOC_TYPE,
            customer_project_id=PROJ,
            site_id=None,
            order_id=None,
            scope_key=SCOPE,
            created_by=author,
        )
    repository.insert_document_version(
        conn,
        version_id=str(uuid.uuid4()),
        document_id=document_id,
        version=new_version,
        file_name=file_name,
        s3_key=f"project-documents/{PROJ}/{document_id}/v{new_version}",
        mime_type=mime,
        size_bytes=size,
        author=author,
    )
    return document_id, new_version


# --------------------------------------------------------------------------
# Sequential versioning
# --------------------------------------------------------------------------


def test_sequential_uploads_version_the_same_header() -> None:
    fake = _fake()
    doc_id, v1 = db.transaction(
        lambda c: _attach(c, new_document_id=str(uuid.uuid4())),
        provider=_FakeProvider(fake),
    )
    doc_id2, v2 = db.transaction(
        lambda c: _attach(c, new_document_id=str(uuid.uuid4()), file_name="sow2.pdf"),
        provider=_FakeProvider(fake),
    )
    assert doc_id == doc_id2  # the same header
    assert (v1, v2) == (1, 2)
    headers = fake.tables["project_document"]
    assert len(headers) == 1  # exactly one header
    assert int(headers[0]["current_version"]) == 2
    versions = repository.list_document_versions(fake, document_id=doc_id)
    assert [int(v["version"]) for v in versions] == [1, 2]
    # Version 1 is unchanged by version 2 (immutable rows).
    v1_row = repository.get_document_version(fake, document_id=doc_id, version=1)
    assert v1_row is not None
    assert v1_row["file_name"] == "sow.pdf"


def test_different_scope_is_a_separate_document() -> None:
    fake = _fake()
    # Project-scope document.
    db.transaction(
        lambda c: _attach(c, new_document_id=str(uuid.uuid4())),
        provider=_FakeProvider(fake),
    )
    # A site-scope document with the same name+type is a **different** identity
    # (different scope_key) → a separate header.
    site_scope = "site:22222222-2222-4222-8222-222222222222"
    header = repository.get_document_header_by_identity(
        fake,
        name_key=NAME_KEY,
        document_type=DOC_TYPE,
        customer_project_id=PROJ,
        scope_key=site_scope,
    )
    assert header is None  # the site-scope identity does not collide
    project_headers = repository.list_project_scope_documents(fake, PROJ)
    assert len(project_headers) == 1


# --------------------------------------------------------------------------
# The OCC-conditional bump
# --------------------------------------------------------------------------


def test_conditional_bump_matches_only_the_expected_version() -> None:
    fake = _fake()
    doc_id = str(uuid.uuid4())
    repository.insert_document_header(
        fake,
        document_id=doc_id,
        name="SOW-2027",
        name_key=NAME_KEY,
        description=None,
        document_type=DOC_TYPE,
        customer_project_id=PROJ,
        site_id=None,
        order_id=None,
        scope_key=SCOPE,
        created_by="pm-1",
    )
    # The bump applies at the expected version.
    assert (
        repository.bump_document_header(
            fake,
            document_id=doc_id,
            expected_version=1,
            name="SOW-2027",
            description=None,
        )
        is True
    )
    assert (
        int(repository.get_document_header_by_id(fake, doc_id)["current_version"]) == 2
    )
    # A stale expected_version matches no row (the concurrent-bump loser).
    assert (
        repository.bump_document_header(
            fake,
            document_id=doc_id,
            expected_version=1,
            name="SOW-2027",
            description=None,
        )
        is False
    )


# --------------------------------------------------------------------------
# The two pinned guarantees
# --------------------------------------------------------------------------


def test_concurrent_same_identity_yields_one_header_and_versions_1_2() -> None:
    """The lost-race simulation: this transaction's header INSERT loses to a
    concurrent committer (UniqueViolation), the winner's header is applied on
    rollback, and the retry re-selects it — becoming version 2 on the **same**
    header (exactly one header, versions 1+2)."""
    fake = _fake()
    winner_id = str(uuid.uuid4())
    # The winner's committed version-1 row (the concurrent committer's work).
    fake.seed(
        "project_document_version",
        [
            {
                "id": str(uuid.uuid4()),
                "document_id": winner_id,
                "version": 1,
                "file_name": "sow-winner.pdf",
                "s3_key": f"project-documents/{PROJ}/{winner_id}/v1",
                "mime_type": "application/pdf",
                "size_bytes": 90,
                "author": "pm-winner",
            }
        ],
    )
    # Arm the lost race: our header INSERT loses; the winner's header is applied
    # when our transaction rolls back.
    fake.arm_race_once(
        "INSERT INTO project_document (",
        winner_table="project_document",
        winner_rows=[_header_row(winner_id, current_version=1)],
    )
    loser_id = str(uuid.uuid4())
    doc_id, new_version = projection.run_transaction(
        lambda c: _attach(c, new_document_id=loser_id),
        provider=_FakeProvider(fake),
    )
    # The loser joined the winner's header — not its own.
    assert doc_id == winner_id
    assert new_version == 2
    headers = fake.tables["project_document"]
    assert len(headers) == 1  # exactly one header
    assert str(headers[0]["id"]) == winner_id
    assert int(headers[0]["current_version"]) == 2
    versions = repository.list_document_versions(fake, document_id=winner_id)
    assert [int(v["version"]) for v in versions] == [1, 2]


def test_duplicate_version_insert_fails_instead_of_overwriting() -> None:
    """The second invariant layer: a duplicate (document_id, version) insert
    raises ``UniqueViolation`` (the UNIQUE constraint) — it fails instead of
    silently overwriting the immutable row."""
    fake = _fake()
    doc_id = str(uuid.uuid4())
    repository.insert_document_header(
        fake,
        document_id=doc_id,
        name="SOW-2027",
        name_key=NAME_KEY,
        description=None,
        document_type=DOC_TYPE,
        customer_project_id=PROJ,
        site_id=None,
        order_id=None,
        scope_key=SCOPE,
        created_by="pm-1",
    )
    repository.insert_document_version(
        fake,
        version_id=str(uuid.uuid4()),
        document_id=doc_id,
        version=1,
        file_name="sow.pdf",
        s3_key=f"project-documents/{PROJ}/{doc_id}/v1",
        mime_type="application/pdf",
        size_bytes=100,
        author="pm-1",
    )
    # Model the DB's UNIQUE (document_id, version) enforcement.
    fake._unique_violation_on = "INSERT INTO project_document_version"
    with pytest.raises(psycopg.errors.UniqueViolation):
        repository.insert_document_version(
            fake,
            version_id=str(uuid.uuid4()),
            document_id=doc_id,
            version=1,  # duplicate
            file_name="sow-evil.pdf",
            s3_key=f"project-documents/{PROJ}/{doc_id}/v1",
            mime_type="application/pdf",
            size_bytes=999,
            author="pm-evil",
        )
    # The original version-1 row is unchanged (no overwrite).
    row = repository.get_document_version(fake, document_id=doc_id, version=1)
    assert row is not None
    assert row["file_name"] == "sow.pdf"
    assert row["author"] == "pm-1"


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _fake():
    from fakedb import FakeDSQL

    return FakeDSQL()


class _FakeProvider:
    """A ConnectionProvider returning one fixed FakeDSQL connection."""

    def __init__(self, conn: Any) -> None:
        self.conn = conn

    def connect(self) -> Any:
        return self.conn

    def invalidate(self, conn: Any) -> None:
        pass
