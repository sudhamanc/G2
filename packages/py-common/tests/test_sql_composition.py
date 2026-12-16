"""Unit tests for the validated SQL-composition helpers (design §C.2 / ADR-0033).

The identifier family, the fail-closed ``ValueError`` messages (never echoing
the rejected value — threat model R-2), the SEC-TM-1 trailing-newline pin,
the fragment restrictions and the byte-shape goldens against the statements
being migrated (design §B semantics 5, §E.3).
"""

from __future__ import annotations

import pytest

from galaxy_common.db import (
    SQL_IDENTIFIER_RE,
    column_list,
    count_from,
    insert_into,
    order_by_clause,
    safe_identifier,
    select_from,
    update_from,
)

#: The ten registry table names (the ``GALAXY_OUTBOX_TABLES`` registry;
#: project-management's table is ``project_outbox``).
REGISTRY_TABLES = (
    "billing_bridge_outbox",
    "inventory_sync_outbox",
    "model_registry_outbox",
    "orchestration_outbox",
    "party_account_outbox",
    "product_catalog_outbox",
    "product_ordering_outbox",
    "project_outbox",
    "service_catalog_outbox",
    "service_ordering_outbox",
)

#: The two injection-style hostile strings from the relocated mark scenarios.
HOSTILE_STRINGS = (
    "x'; DROP TABLE service_catalog_spec; --",
    "'; DROP TABLE orchestration_plan; --",
)

#: Real column names from the migrated repositories.
REAL_COLUMNS = (
    "id",
    "aggregate_id",
    "event_type",
    "payload",
    "published_at",
    "created_at",
    "updated_at",
    "service_order_id",
    "product_order_id",
    "generated_at",
    "due_date",
    "valid_for_start",
    "position",
    "version",
    "order_item_id",
    "system_of_record",
    "state",
    "jeopardy",
    "hold_reason",
)


# --------------------------------------------------------------------------
# safe_identifier (task 1.1 / 1.2)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("name", REGISTRY_TABLES)
def test_safe_identifier_accepts_registry_table_names(name: str) -> None:
    assert safe_identifier(name) == name


@pytest.mark.parametrize("name", REAL_COLUMNS)
def test_safe_identifier_accepts_real_column_names(name: str) -> None:
    assert safe_identifier(name) == name


@pytest.mark.parametrize(
    "bad",
    [
        "Outbox",  # uppercase
        "PRODUCT_ORDERING_OUTBOX",
        "1outbox",  # leading digit
        "out box",  # space
        "out.box",  # dot
        "out'box",  # quote
        'out"box',
        "outbox;",  # semicolon
        "out-box",  # hyphen (so "--" can never appear)
        "out/*box",  # comment opener characters
        "",  # empty string
        "product_ordering_outbox\n",  # SEC-TM-1: trailing newline
        *HOSTILE_STRINGS,
    ],
)
def test_safe_identifier_rejects(bad: str) -> None:
    with pytest.raises(ValueError):
        safe_identifier(bad)


def test_safe_identifier_rejects_trailing_newline_sec_tm_1() -> None:
    """SEC-TM-1 (threat model / board m-1584): Python's ``$`` anchor also
    matches immediately before a trailing newline, so ``re.match`` with
    ``…$`` would accept ``"product_ordering_outbox\\n"``. The validator is
    pinned to ``re.fullmatch`` — the newline must fail closed."""
    with pytest.raises(ValueError):
        safe_identifier("product_ordering_outbox\n")
    # The helper contains no `$`-anchored match semantics (task 1.2 verify).
    assert "$" not in SQL_IDENTIFIER_RE.pattern
    assert SQL_IDENTIFIER_RE.fullmatch("product_ordering_outbox\n") is None
    assert SQL_IDENTIFIER_RE.fullmatch("product_ordering_outbox") is not None


def test_safe_identifier_message_never_echoes_value() -> None:
    """Threat model R-2: the rejected value could be request-derived one
    day; echoing it into logs would be log injection."""
    bad = "product_ordering_outbox; DROP TABLE x"
    with pytest.raises(ValueError) as exc_info:
        safe_identifier(bad)
    assert bad not in str(exc_info.value)


# --------------------------------------------------------------------------
# column_list
# --------------------------------------------------------------------------


def test_column_list_joins_with_comma_space() -> None:
    assert column_list("id", "service_order_id", "state") == (
        "id, service_order_id, state"
    )


def test_column_list_rejects_hostile_column_in_the_middle() -> None:
    with pytest.raises(ValueError):
        column_list("id", HOSTILE_STRINGS[0], "state")


def test_column_list_rejects_empty() -> None:
    with pytest.raises(ValueError):
        column_list()


# --------------------------------------------------------------------------
# order_by_clause
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("term", "expected"),
    [
        ("created_at", "created_at"),
        ("generated_at DESC", "generated_at DESC"),
        ("created_at desc", "created_at desc"),
        ("order_item_id ASC", "order_item_id ASC"),
        ("version DESC", "version DESC"),
        ("due_date", "due_date"),
        ("valid_for_start", "valid_for_start"),
    ],
)
def test_order_by_clause_accepts(term: str, expected: str) -> None:
    assert order_by_clause(term) == expected


def test_order_by_clause_emits_term_as_passed() -> None:
    """Threat-model §5.1 pin: validation is case-insensitive (the design's
    "case-folded" pattern) but the emitted text is the term **as passed** —
    byte-identity with the migrated call sites' literals is preserved."""
    assert order_by_clause("GENERATED_AT desc") == "GENERATED_AT desc"


def test_order_by_clause_joins_terms() -> None:
    assert order_by_clause("priority", "created_at DESC") == (
        "priority, created_at DESC"
    )


@pytest.mark.parametrize(
    "bad",
    [
        "created_at; DROP TABLE x",
        "1=1",
        "created_at DESC; --",
        "",
        "created_at, updated_at",  # comma within a term
        "created_at/*x*/",
        "created_at;--",
        "created_at DROP",
        *HOSTILE_STRINGS,
    ],
)
def test_order_by_clause_rejects(bad: str) -> None:
    with pytest.raises(ValueError):
        order_by_clause(bad)


def test_order_by_clause_rejects_empty() -> None:
    with pytest.raises(ValueError):
        order_by_clause()


# --------------------------------------------------------------------------
# select_from / count_from / insert_into / update_from — exact output shapes
# --------------------------------------------------------------------------


def test_select_from_minimal() -> None:
    assert select_from(("id", "state"), "orchestration_plan") == (
        "SELECT id, state FROM orchestration_plan"
    )


def test_select_from_with_where_order_and_limit_offset() -> None:
    sql = select_from(
        ("id",),
        "orchestration_plan",
        where=("id = %s",),
        order_by=("created_at DESC",),
        limit_offset=True,
    )
    assert sql == (
        "SELECT id FROM orchestration_plan WHERE id = %s "
        "ORDER BY created_at DESC LIMIT %s OFFSET %s"
    )


def test_select_from_joins_fragments_with_and() -> None:
    sql = select_from(
        ("id",), "orchestration_plan", where=("deleted_at IS NULL", "state = %s")
    )
    assert sql == (
        "SELECT id FROM orchestration_plan WHERE deleted_at IS NULL AND state = %s"
    )


def test_count_from() -> None:
    assert count_from("orchestration_plan") == (
        "SELECT COUNT(*) FROM orchestration_plan"
    )
    assert count_from("orchestration_plan", where=("state = %s",)) == (
        "SELECT COUNT(*) FROM orchestration_plan WHERE state = %s"
    )


def test_insert_into_placeholder_count_matches_column_count() -> None:
    sql = insert_into(
        "orchestration_plan", ("id", "service_order_id", "product_order_id")
    )
    assert sql == (
        "INSERT INTO orchestration_plan (id, service_order_id, product_order_id) "
        "VALUES (%s, %s, %s)"
    )
    assert sql.count("%s") == 3


def test_update_from() -> None:
    sql = update_from(
        "orchestration_plan",
        set_fragments=("state = %s", "updated_at = now()"),
        where=("id = %s",),
    )
    assert sql == (
        "UPDATE orchestration_plan SET state = %s, updated_at = now() WHERE id = %s"
    )


def test_update_from_rejects_empty_set_fragments() -> None:
    with pytest.raises(ValueError):
        update_from("orchestration_plan", set_fragments=())


@pytest.mark.parametrize(
    "fragment",
    [
        "id = %s; DROP TABLE x",  # statement terminator
        "id = %s --",  # line comment
        "id = %s /* comment",  # block comment opener
    ],
)
def test_fragments_reject_terminator_and_comments(fragment: str) -> None:
    """Defense in depth (§ B semantics 2): the three substrings are rejected
    in every fragment position, and the message never echoes the fragment."""
    with pytest.raises(ValueError) as exc_info:
        select_from(("id",), "t", where=(fragment,))
    assert fragment not in str(exc_info.value)
    with pytest.raises(ValueError):
        count_from("t", where=(fragment,))
    with pytest.raises(ValueError):
        update_from("t", set_fragments=("state = %s",), where=(fragment,))
    with pytest.raises(ValueError):
        update_from("t", set_fragments=(fragment,))


@pytest.mark.parametrize("table", ["Outbox", "1t", "t; DROP", ""])
def test_statement_composers_reject_bad_tables(table: str) -> None:
    with pytest.raises(ValueError):
        select_from(("id",), table)
    with pytest.raises(ValueError):
        count_from(table)
    with pytest.raises(ValueError):
        insert_into(table, ("id",))
    with pytest.raises(ValueError):
        update_from(table, set_fragments=("state = %s",))


# --------------------------------------------------------------------------
# Byte-shape goldens (design §C.2 — the statements being migrated)
# --------------------------------------------------------------------------

#: orchestration's real plan columns (repository.py ``_PLAN_COLUMNS``, as a
#: tuple — the Phase C target shape).
_PLAN_COLUMNS = (
    "id",
    "service_order_id",
    "product_order_id",
    "state",
    "generation",
    "jeopardy",
    "hold_reason",
    "cancellation_ref",
    "last_applied_revision_ref",
    "created_at",
    "updated_at",
)


def test_golden_select_plan_by_id_is_byte_identical() -> None:
    """``select_from`` over orchestration's real plan columns equals the
    legacy f-string statement text exactly (design §C.2)."""
    legacy = (
        "SELECT id, service_order_id, product_order_id, state, generation, "
        "jeopardy, hold_reason, cancellation_ref, last_applied_revision_ref, "
        "created_at, updated_at FROM orchestration_plan WHERE id = %s"
    )
    assert (
        select_from(_PLAN_COLUMNS, "orchestration_plan", where=("id = %s",)) == legacy
    )


def test_golden_outbox_mark_is_byte_identical() -> None:
    """``update_from`` reproduces the ten repository copies' mark text
    exactly (design §C.2 / threat model §5.3)."""
    legacy = (
        "UPDATE product_ordering_outbox SET published_at = now() "
        "WHERE id = %s AND published_at IS NULL"
    )
    assert (
        update_from(
            "product_ordering_outbox",
            set_fragments=("published_at = now()",),
            where=("id = %s", "published_at IS NULL"),
        )
        == legacy
    )


def test_golden_outbox_insert_is_byte_identical() -> None:
    """``insert_into`` regenerates the legacy ``OutboxWriter`` INSERT text
    exactly (task 1.3 / design §B)."""
    legacy = (
        "INSERT INTO outbox (id, aggregate_id, event_type, payload) "
        "VALUES (%s, %s, %s, %s)"
    )
    assert (
        insert_into("outbox", ("id", "aggregate_id", "event_type", "payload")) == legacy
    )
