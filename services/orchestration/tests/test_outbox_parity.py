"""Outbox parity tests (task 2.2): the ``orchestration_outbox`` files are
derived statement-for-statement from py-common's ``OUTBOX_DDL`` (table renamed
per m-0027/D12), and the parity test fails when a statement is altered (the
``service_ordering_outbox`` precedent)."""

from __future__ import annotations

from pathlib import Path

from galaxy_common.events import OUTBOX_DDL

OUTBOX_DIR = Path(__file__).resolve().parent.parent / "outbox"


def _strip_comments(sql: str) -> str:
    lines = [line for line in sql.splitlines() if not line.strip().startswith("--")]
    return "\n".join(lines).strip()


# --------------------------------------------------------------------------
# 4. orchestration_outbox parity with py-common's OUTBOX_DDL (task 2.2)
# --------------------------------------------------------------------------


def test_outbox_files_are_derived_from_outbox_ddl() -> None:
    """Each ``outbox/`` file is the corresponding ``OUTBOX_DDL`` statement
    with the table renamed ``outbox`` → ``orchestration_outbox`` — statement
    for statement, so the custom resource's bundled copy stays faithful to
    py-common's contract (the ``service_ordering_outbox`` precedent)."""
    files = sorted(OUTBOX_DIR.glob("*.sql"))
    assert len(files) == len(OUTBOX_DDL), (
        "the outbox/ directory must mirror OUTBOX_DDL statement for statement"
    )
    for path, ddl in zip(files, OUTBOX_DDL):
        body = _strip_comments(path.read_text(encoding="utf-8"))
        expected = ddl.replace("outbox", "orchestration_outbox")
        assert body == expected, f"{path.name} drifted from OUTBOX_DDL"


def test_outbox_parity_test_fails_when_a_statement_is_altered() -> None:
    """The parity test is a real guard: altering one derived statement makes
    the comparison fail (task 2.2 verify — "fails when a statement is
    altered")."""
    files = sorted(OUTBOX_DIR.glob("*.sql"))
    ddl = OUTBOX_DDL[0]
    altered = ddl.replace(
        "published_at timestamptz", "published_at timestamptz NOT NULL"
    )
    expected = altered.replace("outbox", "orchestration_outbox")
    body = _strip_comments(files[0].read_text(encoding="utf-8"))
    assert body != expected, "the parity comparison must detect an altered statement"


def test_outbox_files_are_one_statement_each() -> None:
    for path in sorted(OUTBOX_DIR.glob("*.sql")):
        body = _strip_comments(path.read_text(encoding="utf-8"))
        assert body.count(";") == 1, f"{path.name}: expected one statement"
        assert body.endswith(";")
