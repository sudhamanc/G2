"""Parameterized SQL work functions for the archetype and modifier registry.

Design › Detailed design › Data model, Workflows A/B/E and Handlers (task 4.4).
Every statement is a fixed SQL literal with ``%s`` placeholders; values are
only ever bound parameters (AGENTS.md §8.4). There are no runtime-built SQL
strings, no f-string SQL and no string concatenation: the filter shapes are
fixed complete literals selected by which filters are present.

**Shared guard row (F-1 write-skew serializer).** Every transaction that
creates, edits or retires an archetype or modifier definition — and the
``published → retired`` transaction of a fulfillment pattern — calls
:func:`upsert_registry_guard` **first** inside its OCC-retried transaction body
with :data:`REGISTRY_GUARD_KEY`. Concurrent writers collide on the guard row
(``40001``) and the whole body retries; the loser re-validates against the
winner's committed rows.

**Governance integrity.** Definitions are retired, never deleted: no statement
in this module deletes an archetype or modifier row. The single ``DELETE`` is
the same-transaction wholesale replacement of an archetype's child variant rows
(:func:`replace_archetype_variants`). ``jsonb`` columns (``applicable_modifiers``,
``condition``, ``allowed_values``) are decoded in memory and never filtered,
joined or sorted in SQL.

**Internal row shapes (snake_case, as returned by the load/list functions):**

- archetype: ``id, code, name, description, status, pattern_id, ponr_milestone,
  applicable_modifiers, created_by, created_at, updated_at, variants`` where
  each variant is ``id, archetype_id, position, pattern_id,
  ponr_milestone_override, condition``;
- modifier: ``id, code, name, description, effect, value_type, minimum,
  maximum, allowed_values, status, created_by, created_at, updated_at``.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import psycopg.errors
from galaxy_common.db import Executor
from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = [
    "REGISTRY_GUARD_KEY",
    "active_archetype_conditions_for_modifier",
    "active_archetype_pattern_refs",
    "active_archetypes_applying_modifier",
    "archetype_referrer_for_pattern",
    "insert_archetype",
    "insert_modifier",
    "list_archetypes",
    "list_modifiers",
    "load_archetype",
    "load_archetype_by_code",
    "load_modifier",
    "load_modifier_by_code",
    "replace_archetype_variants",
    "retire_archetype",
    "retire_modifier",
    "update_archetype_content",
    "update_modifier_content",
    "upsert_registry_guard",
]

type Doc = dict[str, Any]

# --------------------------------------------------------------------------
# Shared guard row (migration 0066; design › Data model, › Concurrency)
# --------------------------------------------------------------------------

#: The single constant guard key (design › Data model).
REGISTRY_GUARD_KEY = "archetype-registry"

#: The fixed design literal for the shared guard row (parameterized key).
_UPSERT_REGISTRY_GUARD = (
    "INSERT INTO service_catalog_registry_guard (guard_key, row_version) "
    "VALUES (%s, 1) ON CONFLICT (guard_key) DO UPDATE SET "
    "row_version = service_catalog_registry_guard.row_version + 1, "
    "updated_at = now()"
)


def upsert_registry_guard(conn: Executor, guard_key: str) -> None:
    """Upsert the shared registry guard row (the write-skew serializer).

    Called first inside every archetype/modifier write transaction and the
    fulfillment-pattern retirement transaction; an OCC write-write collision on
    this row retries the whole transaction body (design › Concurrency).
    """
    conn.execute(_UPSERT_REGISTRY_GUARD, (guard_key,))


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _rows(result: Any) -> list[tuple[Any, ...]]:
    fetchall = getattr(result, "fetchall", None)
    if callable(fetchall):
        return [tuple(r) for r in fetchall()]
    if isinstance(result, (list, tuple)):
        return [tuple(r) for r in result]
    return []


def _rowcount(result: Any) -> int:
    rowcount = getattr(result, "rowcount", None)
    return rowcount if isinstance(rowcount, int) and rowcount >= 0 else 0


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    return value.isoformat() if isinstance(value, datetime) else str(value)


def _jsonb(value: Any) -> Any:
    """Decode a jsonb value (psycopg returns objects; tolerate raw text)."""
    if isinstance(value, str):
        return json.loads(value)
    return value


# --------------------------------------------------------------------------
# Archetypes and their variant rows
# --------------------------------------------------------------------------

_SELECT_ARCHETYPE_BY_ID = (
    "SELECT id, code, name, description, status, pattern_id, ponr_milestone, "
    "applicable_modifiers, created_by, created_at, updated_at "
    "FROM service_catalog_archetype WHERE id = %s"
)
_SELECT_ARCHETYPE_BY_CODE = (
    "SELECT id, code, name, description, status, pattern_id, ponr_milestone, "
    "applicable_modifiers, created_by, created_at, updated_at "
    "FROM service_catalog_archetype WHERE code = %s"
)
_ARCHETYPE_COUNT = "SELECT COUNT(*) FROM service_catalog_archetype"
_ARCHETYPE_COUNT_STATUS = (
    "SELECT COUNT(*) FROM service_catalog_archetype WHERE status = %s"
)
_ARCHETYPE_COUNT_CODE = "SELECT COUNT(*) FROM service_catalog_archetype WHERE code = %s"
_ARCHETYPE_COUNT_STATUS_CODE = (
    "SELECT COUNT(*) FROM service_catalog_archetype WHERE status = %s AND code = %s"
)
_ARCHETYPE_LIST = (
    "SELECT id, code, name, description, status, pattern_id, ponr_milestone, "
    "applicable_modifiers, created_by, created_at, updated_at "
    "FROM service_catalog_archetype "
    "ORDER BY created_at, id LIMIT %s OFFSET %s"
)
_ARCHETYPE_LIST_STATUS = (
    "SELECT id, code, name, description, status, pattern_id, ponr_milestone, "
    "applicable_modifiers, created_by, created_at, updated_at "
    "FROM service_catalog_archetype WHERE status = %s "
    "ORDER BY created_at, id LIMIT %s OFFSET %s"
)
_ARCHETYPE_LIST_CODE = (
    "SELECT id, code, name, description, status, pattern_id, ponr_milestone, "
    "applicable_modifiers, created_by, created_at, updated_at "
    "FROM service_catalog_archetype WHERE code = %s "
    "ORDER BY created_at, id LIMIT %s OFFSET %s"
)
_ARCHETYPE_LIST_STATUS_CODE = (
    "SELECT id, code, name, description, status, pattern_id, ponr_milestone, "
    "applicable_modifiers, created_by, created_at, updated_at "
    "FROM service_catalog_archetype WHERE status = %s AND code = %s "
    "ORDER BY created_at, id LIMIT %s OFFSET %s"
)
_SELECT_VARIANTS = (
    "SELECT id, archetype_id, position, pattern_id, ponr_milestone_override, "
    "condition FROM service_catalog_archetype_variant "
    "WHERE archetype_id = %s ORDER BY position"
)
_INSERT_ARCHETYPE = (
    "INSERT INTO service_catalog_archetype "
    "(id, code, name, description, pattern_id, ponr_milestone, "
    "applicable_modifiers, created_by, status) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, 'active')"
)
_INSERT_VARIANT = (
    "INSERT INTO service_catalog_archetype_variant "
    "(id, archetype_id, position, pattern_id, ponr_milestone_override, condition) "
    "VALUES (%s, %s, %s, %s, %s, %s::jsonb)"
)
_UPDATE_ARCHETYPE_CONTENT = (
    "UPDATE service_catalog_archetype SET name = %s, description = %s, "
    "pattern_id = %s, ponr_milestone = %s, applicable_modifiers = %s::jsonb, "
    "updated_at = now() WHERE id = %s"
)
_RETIRE_ARCHETYPE = (
    "UPDATE service_catalog_archetype SET status = 'retired', updated_at = now() "
    "WHERE id = %s AND status = 'active'"
)
_DELETE_ARCHETYPE_VARIANTS = (
    "DELETE FROM service_catalog_archetype_variant WHERE archetype_id = %s"
)


def _archetype_from_row(row: tuple[Any, ...]) -> Doc:
    return {
        "id": str(row[0]),
        "code": str(row[1]),
        "name": str(row[2]),
        "description": row[3],
        "status": str(row[4]),
        "pattern_id": str(row[5]),
        "ponr_milestone": str(row[6]),
        "applicable_modifiers": _jsonb(row[7]) or [],
        "created_by": str(row[8]),
        "created_at": _iso(row[9]),
        "updated_at": _iso(row[10]),
    }


def _variant_from_row(row: tuple[Any, ...]) -> Doc:
    return {
        "id": str(row[0]),
        "archetype_id": str(row[1]),
        "position": int(row[2]),
        "pattern_id": str(row[3]),
        "ponr_milestone_override": row[4],
        "condition": _jsonb(row[5]) or [],
    }


def _load_variants(conn: Executor, archetype_id: str) -> list[Doc]:
    return [
        _variant_from_row(row)
        for row in _rows(conn.execute(_SELECT_VARIANTS, (archetype_id,)))
    ]


def _insert_variants(
    conn: Executor, archetype_id: str, variants: Sequence[Doc]
) -> None:
    for position, variant in enumerate(variants):
        condition = variant.get("condition") or []
        conn.execute(
            _INSERT_VARIANT,
            (
                str(uuid.uuid4()),
                archetype_id,
                position,
                str(variant["pattern_id"]),
                variant.get("ponr_milestone_override"),
                json.dumps(list(condition)),
            ),
        )


def load_archetype(conn: Executor, archetype_id: str) -> Doc | None:
    """Load one archetype with its variants (ordered by ``position``), or None."""
    rows = _rows(conn.execute(_SELECT_ARCHETYPE_BY_ID, (archetype_id,)))
    if not rows:
        return None
    archetype = _archetype_from_row(rows[0])
    archetype["variants"] = _load_variants(conn, str(archetype["id"]))
    return archetype


def load_archetype_by_code(conn: Executor, code: str) -> Doc | None:
    """Load the archetype with this exact ``code`` (with variants), or None."""
    rows = _rows(conn.execute(_SELECT_ARCHETYPE_BY_CODE, (code,)))
    if not rows:
        return None
    archetype = _archetype_from_row(rows[0])
    archetype["variants"] = _load_variants(conn, str(archetype["id"]))
    return archetype


def list_archetypes(
    conn: Executor,
    *,
    status: str | None = None,
    code: str | None = None,
    offset: int,
    limit: int,
) -> tuple[int, list[Doc]]:
    """One page (``created_at, id``) with each archetype's variants and the
    filtered ``COUNT(*)``. ``status``/``code`` are exact filters bound as
    parameters; ``offset``/``limit`` are bound too. ``fields=`` never reaches
    SQL (post-query projection in the handler)."""
    if status is not None and code is not None:
        count_sql = _ARCHETYPE_COUNT_STATUS_CODE
        list_sql = _ARCHETYPE_LIST_STATUS_CODE
        filter_params: tuple[Any, ...] = (status, code)
    elif status is not None:
        count_sql = _ARCHETYPE_COUNT_STATUS
        list_sql = _ARCHETYPE_LIST_STATUS
        filter_params = (status,)
    elif code is not None:
        count_sql = _ARCHETYPE_COUNT_CODE
        list_sql = _ARCHETYPE_LIST_CODE
        filter_params = (code,)
    else:
        count_sql = _ARCHETYPE_COUNT
        list_sql = _ARCHETYPE_LIST
        filter_params = ()

    count_rows = _rows(conn.execute(count_sql, filter_params))
    total = int(count_rows[0][0]) if count_rows else 0
    rows = _rows(conn.execute(list_sql, (*filter_params, limit, offset)))
    items: list[Doc] = []
    for row in rows:
        archetype = _archetype_from_row(row)
        archetype["variants"] = _load_variants(conn, str(archetype["id"]))
        items.append(archetype)
    return total, items


def insert_archetype(
    conn: Executor,
    *,
    archetype_id: str,
    code: str,
    name: str,
    description: str | None,
    pattern_id: str,
    ponr_milestone: str,
    applicable_modifiers: Sequence[str],
    created_by: str,
    variants: Sequence[Doc] = (),
) -> Doc:
    """Insert an ``active`` archetype and its variant rows (positions 0..n-1).

    A ``UNIQUE (code)`` violation (SQLSTATE ``23505``) maps to 409
    ``StateConflict`` naming the duplicate code; nothing is inserted for the
    failed attempt (the caller runs this inside its OCC-retried transaction).
    """
    try:
        conn.execute(
            _INSERT_ARCHETYPE,
            (
                archetype_id,
                code,
                name,
                description,
                pattern_id,
                ponr_milestone,
                json.dumps(list(applicable_modifiers)),
                created_by,
            ),
        )
    except psycopg.errors.UniqueViolation as exc:
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=f"Archetype with code '{code}' already exists",
        ) from exc
    _insert_variants(conn, archetype_id, variants)
    return load_archetype(conn, archetype_id) or {}


def update_archetype_content(
    conn: Executor,
    archetype_id: str,
    *,
    name: str,
    description: str | None,
    pattern_id: str,
    ponr_milestone: str,
    applicable_modifiers: Sequence[str],
) -> None:
    """Apply a content edit with the **effective** values (absent fields keep
    their loaded values — the caller passes them). The handler enforces the
    state rules; variants are replaced separately via
    :func:`replace_archetype_variants` when the patch touches them."""
    conn.execute(
        _UPDATE_ARCHETYPE_CONTENT,
        (
            name,
            description,
            pattern_id,
            ponr_milestone,
            json.dumps(list(applicable_modifiers)),
            archetype_id,
        ),
    )


def retire_archetype(conn: Executor, archetype_id: str) -> int:
    """The guarded ``active → retired`` update; returns the rowcount.

    Rowcount 1 → this call retired the definition (the caller audits and writes
    the outbox row); rowcount 0 → it was already retired by a concurrent call
    (the caller answers the state no-op, with no second event). There is no
    update path back to ``active``.
    """
    return _rowcount(conn.execute(_RETIRE_ARCHETYPE, (archetype_id,)))


def replace_archetype_variants(
    conn: Executor, archetype_id: str, variants: Sequence[Doc]
) -> None:
    """Replace the archetype's variant rows wholesale in the caller's
    transaction: delete the child rows by ``archetype_id`` then insert
    positions 0..n-1 (design › Concurrency)."""
    conn.execute(_DELETE_ARCHETYPE_VARIANTS, (archetype_id,))
    _insert_variants(conn, archetype_id, variants)


# --------------------------------------------------------------------------
# Modifiers
# --------------------------------------------------------------------------

_SELECT_MODIFIER_BY_ID = (
    "SELECT id, code, name, description, effect, value_type, minimum, maximum, "
    "allowed_values, status, created_by, created_at, updated_at "
    "FROM service_catalog_modifier WHERE id = %s"
)
_SELECT_MODIFIER_BY_CODE = (
    "SELECT id, code, name, description, effect, value_type, minimum, maximum, "
    "allowed_values, status, created_by, created_at, updated_at "
    "FROM service_catalog_modifier WHERE code = %s"
)
_MODIFIER_COUNT = "SELECT COUNT(*) FROM service_catalog_modifier"
_MODIFIER_COUNT_STATUS = (
    "SELECT COUNT(*) FROM service_catalog_modifier WHERE status = %s"
)
_MODIFIER_COUNT_CODE = "SELECT COUNT(*) FROM service_catalog_modifier WHERE code = %s"
_MODIFIER_COUNT_STATUS_CODE = (
    "SELECT COUNT(*) FROM service_catalog_modifier WHERE status = %s AND code = %s"
)
_MODIFIER_LIST = (
    "SELECT id, code, name, description, effect, value_type, minimum, maximum, "
    "allowed_values, status, created_by, created_at, updated_at "
    "FROM service_catalog_modifier "
    "ORDER BY created_at, id LIMIT %s OFFSET %s"
)
_MODIFIER_LIST_STATUS = (
    "SELECT id, code, name, description, effect, value_type, minimum, maximum, "
    "allowed_values, status, created_by, created_at, updated_at "
    "FROM service_catalog_modifier WHERE status = %s "
    "ORDER BY created_at, id LIMIT %s OFFSET %s"
)
_MODIFIER_LIST_CODE = (
    "SELECT id, code, name, description, effect, value_type, minimum, maximum, "
    "allowed_values, status, created_by, created_at, updated_at "
    "FROM service_catalog_modifier WHERE code = %s "
    "ORDER BY created_at, id LIMIT %s OFFSET %s"
)
_MODIFIER_LIST_STATUS_CODE = (
    "SELECT id, code, name, description, effect, value_type, minimum, maximum, "
    "allowed_values, status, created_by, created_at, updated_at "
    "FROM service_catalog_modifier WHERE status = %s AND code = %s "
    "ORDER BY created_at, id LIMIT %s OFFSET %s"
)
_INSERT_MODIFIER = (
    "INSERT INTO service_catalog_modifier "
    "(id, code, name, description, effect, value_type, minimum, maximum, "
    "allowed_values, created_by, status) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, 'active')"
)
_UPDATE_MODIFIER_CONTENT = (
    "UPDATE service_catalog_modifier SET name = %s, description = %s, "
    "effect = %s, minimum = %s, maximum = %s, allowed_values = %s::jsonb, "
    "updated_at = now() WHERE id = %s"
)
_RETIRE_MODIFIER = (
    "UPDATE service_catalog_modifier SET status = 'retired', updated_at = now() "
    "WHERE id = %s AND status = 'active'"
)


def _modifier_from_row(row: tuple[Any, ...]) -> Doc:
    return {
        "id": str(row[0]),
        "code": str(row[1]),
        "name": str(row[2]),
        "description": row[3],
        "effect": str(row[4]),
        "value_type": str(row[5]),
        "minimum": row[6],
        "maximum": row[7],
        "allowed_values": _jsonb(row[8]) or [],
        "status": str(row[9]),
        "created_by": str(row[10]),
        "created_at": _iso(row[11]),
        "updated_at": _iso(row[12]),
    }


def load_modifier(conn: Executor, modifier_id: str) -> Doc | None:
    """Load one modifier definition by id, or None."""
    rows = _rows(conn.execute(_SELECT_MODIFIER_BY_ID, (modifier_id,)))
    return _modifier_from_row(rows[0]) if rows else None


def load_modifier_by_code(conn: Executor, code: str) -> Doc | None:
    """Load the modifier definition with this exact ``code``, or None."""
    rows = _rows(conn.execute(_SELECT_MODIFIER_BY_CODE, (code,)))
    return _modifier_from_row(rows[0]) if rows else None


def list_modifiers(
    conn: Executor,
    *,
    status: str | None = None,
    code: str | None = None,
    offset: int,
    limit: int,
) -> tuple[int, list[Doc]]:
    """One page (``created_at, id``) plus the filtered ``COUNT(*)``. The
    ``status``/``code`` exact filters and ``offset``/``limit`` are bound as
    parameters; ``fields=`` never reaches SQL."""
    if status is not None and code is not None:
        count_sql = _MODIFIER_COUNT_STATUS_CODE
        list_sql = _MODIFIER_LIST_STATUS_CODE
        filter_params: tuple[Any, ...] = (status, code)
    elif status is not None:
        count_sql = _MODIFIER_COUNT_STATUS
        list_sql = _MODIFIER_LIST_STATUS
        filter_params = (status,)
    elif code is not None:
        count_sql = _MODIFIER_COUNT_CODE
        list_sql = _MODIFIER_LIST_CODE
        filter_params = (code,)
    else:
        count_sql = _MODIFIER_COUNT
        list_sql = _MODIFIER_LIST
        filter_params = ()

    count_rows = _rows(conn.execute(count_sql, filter_params))
    total = int(count_rows[0][0]) if count_rows else 0
    rows = _rows(conn.execute(list_sql, (*filter_params, limit, offset)))
    return total, [_modifier_from_row(row) for row in rows]


def insert_modifier(
    conn: Executor,
    *,
    modifier_id: str,
    code: str,
    name: str,
    description: str | None,
    effect: str,
    value_type: str,
    minimum: int | None,
    maximum: int | None,
    allowed_values: Sequence[str],
    created_by: str,
) -> Doc:
    """Insert an ``active`` modifier definition with its value domain.

    A ``UNIQUE (code)`` violation (SQLSTATE ``23505``) maps to 409
    ``StateConflict`` naming the duplicate code; nothing is inserted for the
    failed attempt.
    """
    try:
        conn.execute(
            _INSERT_MODIFIER,
            (
                modifier_id,
                code,
                name,
                description,
                effect,
                value_type,
                minimum,
                maximum,
                json.dumps(list(allowed_values)),
                created_by,
            ),
        )
    except psycopg.errors.UniqueViolation as exc:
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message=f"Modifier with code '{code}' already exists",
        ) from exc
    return load_modifier(conn, modifier_id) or {}


def update_modifier_content(
    conn: Executor,
    modifier_id: str,
    *,
    name: str,
    description: str | None,
    effect: str,
    minimum: int | None,
    maximum: int | None,
    allowed_values: Sequence[str],
) -> None:
    """Apply a content/domain edit with the **effective** values (absent fields
    keep their loaded values — the caller passes them; the handler validated
    the effective domain and state). ``code`` and ``value_type`` are immutable
    and never in the SET list."""
    conn.execute(
        _UPDATE_MODIFIER_CONTENT,
        (
            name,
            description,
            effect,
            minimum,
            maximum,
            json.dumps(list(allowed_values)),
            modifier_id,
        ),
    )


def retire_modifier(conn: Executor, modifier_id: str) -> int:
    """The guarded ``active → retired`` update; returns the rowcount (0 = the
    definition was already retired; the caller answers the state no-op, with no
    second event). There is no update path back to ``active``."""
    return _rowcount(conn.execute(_RETIRE_MODIFIER, (modifier_id,)))


# --------------------------------------------------------------------------
# Local guard queries
# --------------------------------------------------------------------------

_SELECT_ARCHETYPE_REFERRER_BASE = (
    "SELECT id, code, status FROM service_catalog_archetype "
    "WHERE pattern_id = %s ORDER BY created_at, id LIMIT 1"
)
_SELECT_ARCHETYPE_REFERRER_VARIANT = (
    "SELECT a.id, a.code, a.status FROM service_catalog_archetype_variant v "
    "JOIN service_catalog_archetype a ON a.id = v.archetype_id "
    "WHERE v.pattern_id = %s ORDER BY a.created_at, a.id, v.position LIMIT 1"
)
_SELECT_ACTIVE_ARCHETYPE_BASE_REFS = (
    "SELECT id, code, pattern_id FROM service_catalog_archetype "
    "WHERE status = 'active' ORDER BY created_at, id"
)
_SELECT_ACTIVE_ARCHETYPE_VARIANT_REFS = (
    "SELECT a.id, a.code, v.pattern_id FROM service_catalog_archetype_variant v "
    "JOIN service_catalog_archetype a ON a.id = v.archetype_id "
    "WHERE a.status = 'active' ORDER BY a.created_at, a.id, v.position"
)
_SELECT_ACTIVE_ARCHETYPE_MODIFIERS = (
    "SELECT id, code, applicable_modifiers FROM service_catalog_archetype "
    "WHERE status = 'active' ORDER BY created_at, id"
)
_SELECT_ACTIVE_ARCHETYPE_CONDITIONS = (
    "SELECT a.id, a.code, v.condition FROM service_catalog_archetype_variant v "
    "JOIN service_catalog_archetype a ON a.id = v.archetype_id "
    "WHERE a.status = 'active' ORDER BY a.created_at, a.id, v.position"
)


def archetype_referrer_for_pattern(conn: Executor, pattern_id: str) -> Doc | None:
    """First archetype referencing the pattern, as base or as a variant.

    Spans **any** status (active or retired) — the pattern-retirement guard
    (design › Workflow E). The base reference is checked first, then the
    variant join; each query is indexed (0059/0061) and deterministic.
    """
    base_rows = _rows(conn.execute(_SELECT_ARCHETYPE_REFERRER_BASE, (pattern_id,)))
    if base_rows:
        return {
            "id": str(base_rows[0][0]),
            "code": str(base_rows[0][1]),
            "status": str(base_rows[0][2]),
            "reference": "base",
        }
    variant_rows = _rows(
        conn.execute(_SELECT_ARCHETYPE_REFERRER_VARIANT, (pattern_id,))
    )
    if variant_rows:
        return {
            "id": str(variant_rows[0][0]),
            "code": str(variant_rows[0][1]),
            "status": str(variant_rows[0][2]),
            "reference": "variant",
        }
    return None


def active_archetype_pattern_refs(
    conn: Executor, *, exclude_archetype_id: str | None = None
) -> list[Doc]:
    """Base and variant pattern references held by active archetypes (the
    reservation rule, design › Workflow A rule 4g). ``exclude_archetype_id``
    omits the candidate being edited; the exclusion is applied in memory so
    the SQL shape stays fixed and no filter value reaches the SQL text.
    """
    refs: list[Doc] = []
    for row in _rows(conn.execute(_SELECT_ACTIVE_ARCHETYPE_BASE_REFS, ())):
        archetype_id = str(row[0])
        if exclude_archetype_id is not None and archetype_id == exclude_archetype_id:
            continue
        refs.append(
            {
                "archetype_id": archetype_id,
                "code": str(row[1]),
                "pattern_id": str(row[2]),
                "reference": "base",
            }
        )
    for row in _rows(conn.execute(_SELECT_ACTIVE_ARCHETYPE_VARIANT_REFS, ())):
        archetype_id = str(row[0])
        if exclude_archetype_id is not None and archetype_id == exclude_archetype_id:
            continue
        refs.append(
            {
                "archetype_id": archetype_id,
                "code": str(row[1]),
                "pattern_id": str(row[2]),
                "reference": "variant",
            }
        )
    return refs


def active_archetypes_applying_modifier(
    conn: Executor, modifier_code: str
) -> list[Doc]:
    """Active archetypes listing ``modifier_code`` in ``applicable_modifiers``.

    The ``jsonb`` column is decoded and evaluated in memory — never filtered in
    SQL (DSQL rule: jsonb is not indexable). The caller uses the first match to
    refuse a modifier retirement (409 naming the archetype).
    """
    found: list[Doc] = []
    for row in _rows(conn.execute(_SELECT_ACTIVE_ARCHETYPE_MODIFIERS, ())):
        modifiers = _jsonb(row[2]) or []
        if isinstance(modifiers, list) and any(
            item == modifier_code for item in modifiers
        ):
            found.append({"id": str(row[0]), "code": str(row[1])})
    return found


def active_archetype_conditions_for_modifier(
    conn: Executor, modifier_code: str
) -> list[Doc]:
    """Every variant-condition pair naming ``modifier_code`` across active
    archetypes (the F-3 domain-edit guard).

    The ``condition`` ``jsonb`` is decoded and evaluated in memory — never
    filtered in SQL. Returns one entry per matching pair with the archetype id
    and code so the caller can name the offending archetype.
    """
    found: list[Doc] = []
    for row in _rows(conn.execute(_SELECT_ACTIVE_ARCHETYPE_CONDITIONS, ())):
        condition = _jsonb(row[2]) or []
        if not isinstance(condition, list):
            continue
        for pair in condition:
            if isinstance(pair, dict) and pair.get("modifier") == modifier_code:
                found.append(
                    {
                        "archetype_id": str(row[0]),
                        "code": str(row[1]),
                        "modifier": modifier_code,
                        "value": pair.get("value"),
                    }
                )
    return found
