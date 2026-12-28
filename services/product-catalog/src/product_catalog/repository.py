"""Parameterized SQL work functions for :func:`galaxy_common.db.transaction`.

Every statement is a fixed literal with ``%s`` placeholders — values are
always parameters, never interpolated into the statement text (AGENTS.md
§8.4; threat-model T-6). The ``fields=`` selection is a **post-query
projection** applied in :mod:`product_catalog.specifications` — it never
reaches the SQL text. The collection filter (``lifecycleStatus``/``name``)
uses fixed condition literals joined with ``AND`` (the identity-access
audit-trail pattern), so the SQL shape is deterministic for a given set of
present filters.

Child rows (characteristics, service links) are removed **explicitly** on
delete — no reliance on FK cascade behaviour the DSQL subset does not
document (design §3.4). The delete guard (non-active + unreferenced) runs in
the **same transaction** as the delete.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Any

from galaxy_common.db import Executor
from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = [
    "add_service_link",
    "check_activation_gate",
    "check_source_expired",
    "copy_specification",
    "create_specification",
    "delete_specification",
    "find_active_in_environment",
    "list_audit_records",
    "list_specifications",
    "load_audit_record",
    "load_spec_environment",
    "load_spec_summary",
    "load_specification",
    "mark_outbox_published",
    "query_expired_batch",
    "reactivate_version",
    "retire_version",
    "update_lifecycle_status",
    "update_spec_effective_dates",
    "update_specification_content",
]

# --------------------------------------------------------------------------
# SQL statement literals (fixed; values are always parameters)
# --------------------------------------------------------------------------

_SPEC_COLUMNS = (
    "id, family_key, family_name, version_number, name, description, "
    "lifecycle_status, environment, valid_from, valid_to, created_at, updated_at, "
    "archetype_code, modifiers"
)

_INSERT_SPEC = (
    "INSERT INTO product_specification "
    "(id, family_key, family_name, version_number, name, description, "
    "lifecycle_status, environment, valid_from, valid_to, archetype_code, modifiers) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)

_SELECT_SPEC_BY_ID = f"SELECT {_SPEC_COLUMNS} FROM product_specification WHERE id = %s"

_SELECT_MAX_VERSION = (
    "SELECT COALESCE(MAX(version_number), 0) FROM product_specification "
    "WHERE family_key = %s AND environment = %s"
)

_CHARACTERISTIC_COLUMNS = (
    "id, name, value_type, required, min_cardinality, max_cardinality, "
    "value_constraints"
)
_INSERT_CHARACTERISTIC = (
    "INSERT INTO product_characteristic "
    "(id, specification_id, name, value_type, required, min_cardinality, "
    "max_cardinality, value_constraints) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
)
_SELECT_CHARACTERISTICS = (
    "SELECT " + _CHARACTERISTIC_COLUMNS + " FROM product_characteristic "
    "WHERE specification_id = %s ORDER BY name"
)
_DELETE_CHARACTERISTICS = (
    "DELETE FROM product_characteristic WHERE specification_id = %s"
)

_LINK_COLUMNS = (
    "id, service_specification_id, service_specification_href, role, created_at"
)
_INSERT_LINK = (
    "INSERT INTO product_service_link "
    "(id, specification_id, service_specification_id, "
    "service_specification_href, role) "
    "VALUES (%s, %s, %s, %s, %s)"
)
_SELECT_LINKS = (
    "SELECT " + _LINK_COLUMNS + " FROM product_service_link "
    "WHERE specification_id = %s ORDER BY created_at"
)
_DELETE_LINKS = "DELETE FROM product_service_link WHERE specification_id = %s"

_SELECT_SPEC_STATUS = "SELECT lifecycle_status FROM product_specification WHERE id = %s"
_COUNT_USAGE = "SELECT COUNT(*) FROM product_spec_usage WHERE specification_id = %s"
_DELETE_SPEC = "DELETE FROM product_specification WHERE id = %s"

_UPDATE_LIFECYCLE = (
    "UPDATE product_specification SET lifecycle_status = %s, updated_at = now() "
    "WHERE id = %s"
)
_UPDATE_CONTENT_NAME = (
    "UPDATE product_specification SET name = %s, updated_at = now() WHERE id = %s"
)
_UPDATE_CONTENT_DESCRIPTION = (
    "UPDATE product_specification SET description = %s, updated_at = now() "
    "WHERE id = %s"
)
_UPDATE_CONTENT_BOTH = (
    "UPDATE product_specification SET name = %s, description = %s, "
    "updated_at = now() WHERE id = %s"
)
_UPDATE_CONTENT_TOUCH = (
    "UPDATE product_specification SET updated_at = now() WHERE id = %s"
)
#: Declaration updates (``archetype_code`` typed; ``modifiers`` jsonb — a bound
#: parameter serialised by the repository, never interpolated).
_UPDATE_DECLARATION = (
    "UPDATE product_specification SET archetype_code = %s, modifiers = %s, "
    "updated_at = now() WHERE id = %s"
)
_UPDATE_ARCHETYPE = (
    "UPDATE product_specification SET archetype_code = %s, updated_at = now() "
    "WHERE id = %s"
)
_UPDATE_MODIFIERS = (
    "UPDATE product_specification SET modifiers = %s, updated_at = now() WHERE id = %s"
)
_UPDATE_EFFECTIVE_DATES = (
    "UPDATE product_specification SET valid_from = %s, valid_to = %s, "
    "updated_at = now() WHERE id = %s"
)
#: The activation gate: returns the row only when ``valid_from`` is in the
#: future per the DATABASE clock (single clock — design D6). 0 rows = gate open.
_SELECT_VALID_FROM_FUTURE = (
    "SELECT valid_from FROM product_specification "
    "WHERE id = %s AND valid_from IS NOT NULL AND valid_from > now()"
)
#: The read-only pre-read of the stored version's environment (the Cedar
#: context source for patch/serviceLink/delete).
_SELECT_ENVIRONMENT = "SELECT environment FROM product_specification WHERE id = %s"

# Collection filters: fixed condition literals (values are parameters), joined
# with AND in a fixed evaluation order so the SQL shape is deterministic.
_COUNT_BASE = "SELECT COUNT(*) FROM product_specification"
_SELECT_SPEC_BASE = f"SELECT {_SPEC_COLUMNS} FROM product_specification"
_LIST_CONDITIONS: dict[str, str] = {
    "lifecycleStatus": "lifecycle_status = %s",
    "name": "name = %s",
    "environment": "environment = %s",
    "archetype": "archetype_code = %s",
}
_LIST_CONDITION_ORDER: tuple[str, ...] = (
    "lifecycleStatus",
    "name",
    "environment",
    "archetype",
)
_LIST_ORDER_BY = " ORDER BY created_at"
_LIST_LIMIT_OFFSET = " LIMIT %s OFFSET %s"

_MARK_OUTBOX_PUBLISHED = (
    "UPDATE product_catalog_outbox SET published_at = now() "
    "WHERE id = %s AND published_at IS NULL"
)

# --------------------------------------------------------------------------
# Promotion apply / rollback primitives (design › Workflows B/C)
# --------------------------------------------------------------------------

#: The full source row INCLUDING ``family_key`` (the copy needs it; the public
#: ``_row_to_spec`` deliberately drops the internal slug).
_SELECT_SPEC_FULL = (
    "SELECT id, family_key, family_name, version_number, name, description, "
    "lifecycle_status, environment, valid_from, valid_to, archetype_code, "
    "modifiers FROM product_specification WHERE id = %s"
)
#: The active predecessor in a target environment (the rollback point), newest
#: first; 0 rows = the family's first promotion in that environment.
_SELECT_ACTIVE_IN_ENV = (
    "SELECT id FROM product_specification "
    "WHERE family_key = %s AND environment = %s AND lifecycle_status = 'active' "
    "ORDER BY version_number DESC LIMIT %s"
)
#: State-guarded conditional swaps (TM-03): a 0-row match means the guard did
#: not hold — the caller maps it to a 409 StateConflict with nothing changed.
_RETIRE_CONDITIONAL = (
    "UPDATE product_specification SET lifecycle_status = 'retired', "
    "updated_at = now() WHERE id = %s AND lifecycle_status = 'active'"
)
_REACTIVATE_CONDITIONAL = (
    "UPDATE product_specification SET lifecycle_status = 'active', "
    "updated_at = now() WHERE id = %s AND lifecycle_status = 'retired'"
)
#: The approval-time source re-check (TM-04): returns the row only when the
#: source's ``valid_to`` has passed per the DATABASE clock (single clock).
#: 0 rows = the source is not expired.
_SELECT_VALID_TO_PASSED = (
    "SELECT valid_to FROM product_specification "
    "WHERE id = %s AND valid_to IS NOT NULL AND valid_to <= now()"
)

# --------------------------------------------------------------------------
# Audit-record reads (task 5.2 — read-only; the table is append-only)
# --------------------------------------------------------------------------

_AUDIT_COLUMNS = (
    "id, entity_type, entity_id, action, actor_id, actor_type, environment, "
    "correlation_id, old_values, new_values, context, recorded_at"
)
_AUDIT_COUNT_BASE = "SELECT COUNT(*) FROM product_catalog_audit_record"
_AUDIT_SELECT_BASE = f"SELECT {_AUDIT_COLUMNS} FROM product_catalog_audit_record"
_AUDIT_SELECT_BY_ID = (
    f"SELECT {_AUDIT_COLUMNS} FROM product_catalog_audit_record WHERE id = %s"
)
#: Collection filters (fixed condition literals joined with AND; values are
#: parameters). ``fields=`` is a post-query projection, never in the SQL text.
_AUDIT_CONDITIONS: dict[str, str] = {
    "entityId": "entity_id = %s",
    "entityType": "entity_type = %s",
    "action": "action = %s",
    "actorId": "actor_id = %s",
    "environment": "environment = %s",
}
_AUDIT_CONDITION_ORDER: tuple[str, ...] = (
    "entityId",
    "entityType",
    "action",
    "actorId",
    "environment",
)
_AUDIT_ORDER_BY = " ORDER BY recorded_at DESC"
_AUDIT_LIMIT_OFFSET = " LIMIT %s OFFSET %s"

# --------------------------------------------------------------------------
# Expiry sweep (task 8.1 — design › Workflows A / ADR-0027)
# --------------------------------------------------------------------------

#: Keyset-paginated selection of the expired ``active`` versions (via
#: ``idx_product_spec_expiry``): ``id > %s`` is the keyset cursor, ``LIMIT %s``
#: the batch size. The conditional retire runs per candidate in its own small
#: transaction (``retire_version``).
_SELECT_EXPIRED_BATCH = (
    "SELECT id, name, version_number, family_name, environment "
    "FROM product_specification "
    "WHERE lifecycle_status = 'active' AND valid_to IS NOT NULL "
    "AND valid_to <= now() AND id > %s "
    "ORDER BY id LIMIT %s"
)
#: The **first** batch has no keyset cursor: ``id`` is a uuid column, so the
#: ``id > %s`` predicate must NOT run with an empty string (real DSQL raises
#: ``InvalidTextRepresentation: invalid input syntax for type uuid: ''``). The
#: first page omits the predicate entirely; subsequent pages stay keyset-
#: paginated on the last row's id.
_SELECT_EXPIRED_FIRST_BATCH = (
    "SELECT id, name, version_number, family_name, environment "
    "FROM product_specification "
    "WHERE lifecycle_status = 'active' AND valid_to IS NOT NULL "
    "AND valid_to <= now() "
    "ORDER BY id LIMIT %s"
)


# --------------------------------------------------------------------------
# Row → resource mapping
# --------------------------------------------------------------------------


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _normalise_modifiers(modifiers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalise a declaration: sorted by modifier code (design › Guard rules 5).

    The declaration array is stored normalised so reads are deterministic; the
    list is copied (the caller's list is never mutated).
    """
    return sorted(modifiers, key=lambda item: str(item.get("modifier", "")))


def _modifiers_to_jsonb(modifiers: list[dict[str, Any]] | None) -> str | None:
    """Serialise a normalised declaration for the ``modifiers`` jsonb column
    (a bound parameter; never interpolated into the SQL text)."""
    if modifiers is None:
        return None
    return json.dumps(_normalise_modifiers(modifiers))


def _jsonb_param(value: Any) -> str | None:
    """Re-serialise a jsonb column value read back into an INSERT parameter.

    The connector deserialises jsonb to a Python object; an INSERT parameter is
    JSON text. None stays None (a declaration-less legacy row is copied as-is).
    """
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value)


def _modifiers_from_value(value: Any) -> list[dict[str, Any]]:
    """The ``modifiers`` jsonb column as a declaration list.

    The connector deserialises jsonb to a Python list, the fake stores the
    parsed object too; a legacy NULL reads as an empty list (never an error).
    """
    parsed = _jsonb(value)
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, dict)]


def _row_to_spec(row: tuple[Any, ...]) -> dict[str, Any]:
    """Map a ``product_specification`` row to its resource attributes.

    The internal ``family_key`` slug is **not** exposed (design §1: orders cite
    a version id; no consumer needs the key). ``environment`` defaults to
    ``dev`` when absent (the idempotent migration backfill 0012 sets every
    existing row to ``dev``; a seeded fake row without the column reads as
    ``dev``).

    ``archetype``/``modifiers`` are the declaration columns (add-archetype-
    registry task 6.1). A legacy row whose nullable ``archetype_code``/
    ``modifiers`` columns are NULL reads as ``archetype: None`` and an empty
    ``modifiers`` list without error (design › Data model; VS-ADV-1, R-3).
    """
    archetype = row[12]
    return {
        "id": str(row[0]),
        "family_name": str(row[2]),
        "version": int(row[3]),
        "name": str(row[4]),
        "description": row[5],
        "lifecycle_status": str(row[6]),
        "environment": str(row[7]) if row[7] is not None else "dev",
        # Effective dates stay raw (datetime | None) so the handler's window
        # check compares them directly; spec_to_resource serializes them.
        "valid_from": row[8],
        "valid_to": row[9],
        "created_at": _iso(row[10]),
        "updated_at": _iso(row[11]),
        "archetype": str(archetype) if archetype is not None else None,
        "modifiers": _modifiers_from_value(row[13]),
    }


def _constraints_to_jsonb(constraints: dict[str, Any] | None) -> str:
    """Serialize the constraints subset (``allowedValues``/``minValue``/
    ``maxValue``, None values dropped) for the ``value_constraints`` jsonb
    column (design §2 / D4 — never filtered or indexed on)."""
    if not constraints:
        return "{}"
    subset = {
        key: value
        for key, value in constraints.items()
        if key in ("allowedValues", "minValue", "maxValue") and value is not None
    }
    return json.dumps(subset)


def _characteristic_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    """Map a ``product_characteristic`` row to its resource shape."""
    constraints = row[6] if isinstance(row[6], dict) else {}
    char: dict[str, Any] = {
        "name": str(row[1]),
        "valueType": str(row[2]),
        "required": bool(row[3]),
        "cardinality": {
            "min": int(row[4]),
            "max": None if row[5] is None else int(row[5]),
        },
    }
    if constraints:
        char["constraints"] = constraints
    return char


def _characteristic_to_params(
    spec_id: uuid.UUID, char: dict[str, Any]
) -> tuple[Any, ...]:
    """Map a validated characteristic definition to INSERT parameters."""
    cardinality = char.get("cardinality") or {}
    min_card = cardinality.get("min", 0)
    max_card = cardinality.get("max", 1)
    return (
        str(uuid.uuid4()),
        str(spec_id),
        str(char["name"]).strip(),
        str(char["valueType"]),
        bool(char.get("required", False)),
        int(min_card) if min_card is not None else 0,
        None if max_card is None else int(max_card),
        _constraints_to_jsonb(char.get("constraints")),
    )


def _link_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    """Map a ``product_service_link`` row to its resource shape."""
    ref: dict[str, Any] = {"@type": "ServiceSpecification"}
    if row[1] is not None:
        ref["id"] = str(row[1])
    if row[2] is not None:
        ref["href"] = str(row[2])
    return {
        "id": str(row[0]),
        "serviceSpecification": ref,
        "role": str(row[3]),
    }


def _link_to_params(spec_id: uuid.UUID, link: dict[str, Any]) -> tuple[Any, ...]:
    """Map a validated service-link payload to INSERT parameters."""
    ref = link.get("serviceSpecification") or {}
    ref_id = ref.get("id")
    ref_href = ref.get("href")
    return (
        str(uuid.uuid4()),
        str(spec_id),
        str(ref_id).strip() if isinstance(ref_id, str) and ref_id.strip() else None,
        str(ref_href).strip()
        if isinstance(ref_href, str) and ref_href.strip()
        else None,
        str(link["role"]),
    )


# --------------------------------------------------------------------------
# Read work functions
# --------------------------------------------------------------------------


def _rows_of(result: Any) -> list[tuple[Any, ...]]:
    fetchall = getattr(result, "fetchall", None)
    if callable(fetchall):
        return [tuple(row) for row in fetchall()]
    if result is None:
        return []
    if isinstance(result, (list, tuple)):
        return [tuple(row) for row in result]
    return []


def _rowcount(result: Any) -> int:
    """The ``rowcount`` of an UPDATE/DELETE result (0 when the driver does not
    expose it — the conditional-swap callers treat that as "guard did not
    hold", the safe direction)."""
    rowcount = getattr(result, "rowcount", None)
    if isinstance(rowcount, int) and rowcount >= 0:
        return rowcount
    return 0


def load_specification(conn: Executor, spec_id: str) -> dict[str, Any] | None:
    """Load one specification version **with** its children, or None.

    Used by get/patch/delete/serviceLink. The children are loaded with two
    parameterized queries (showcase volumes make the extra round-trips
    negligible).
    """
    spec_rows = _rows_of(conn.execute(_SELECT_SPEC_BY_ID, (spec_id,)))
    if not spec_rows:
        return None
    spec = _row_to_spec(spec_rows[0])
    spec["characteristics"] = [
        _characteristic_from_row(row)
        for row in _rows_of(conn.execute(_SELECT_CHARACTERISTICS, (spec_id,)))
    ]
    spec["service_links"] = [
        _link_from_row(row) for row in _rows_of(conn.execute(_SELECT_LINKS, (spec_id,)))
    ]
    return spec


def list_specifications(
    conn: Executor,
    *,
    lifecycle_status: str | None,
    name: str | None,
    environment: str | None,
    offset: int,
    limit: int,
    archetype: str | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """One page of the collection plus the total count.

    The ``lifecycleStatus``/``name``/``environment``/``archetype`` filters use
    fixed condition literals (values are parameters; the ``archetype`` filter
    is an exact match on the typed ``archetype_code`` column, never on the
    jsonb ``modifiers`` column); ``fields=`` is **not** applied here — it is a
    post-query projection in the handler and never reaches the SQL text.
    """
    values: dict[str, Any] = {}
    if lifecycle_status:
        values["lifecycleStatus"] = lifecycle_status
    if name:
        values["name"] = name
    if environment:
        values["environment"] = environment
    if archetype:
        values["archetype"] = archetype
    conditions = [
        _LIST_CONDITIONS[key] for key in _LIST_CONDITION_ORDER if key in values
    ]
    params: tuple[Any, ...] = tuple(
        values[key] for key in _LIST_CONDITION_ORDER if key in values
    )
    where = " WHERE " + " AND ".join(conditions) if conditions else ""

    count_rows = _rows_of(conn.execute(_COUNT_BASE + where, params))
    total = int(count_rows[0][0]) if count_rows else 0
    rows = _rows_of(
        conn.execute(
            _SELECT_SPEC_BASE + where + _LIST_ORDER_BY + _LIST_LIMIT_OFFSET,
            params + (limit, offset),
        )
    )
    return total, [_row_to_spec(row) for row in rows]


# --------------------------------------------------------------------------
# Create work function (design §3.2)
# --------------------------------------------------------------------------


def create_specification(
    conn: Executor,
    *,
    family_key: str,
    family_name: str,
    version: int | None,
    name: str,
    description: str | None,
    characteristics: list[dict[str, Any]],
    service_links: list[dict[str, Any]],
    environment: str = "dev",
    valid_from: datetime | None = None,
    valid_to: datetime | None = None,
    archetype_code: str | None = None,
    modifiers: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Insert a new draft version (spec row + children) in one transaction.

    The version number is ``version ?? max(version_number)+1`` **computed
    inside this transaction** for the ``(family_key, environment)`` pair
    (design §3.2 + D2 — version numbering is per family AND environment). A
    ``UNIQUE(family_key, environment, version_number)`` violation (explicit-
    version conflict or a concurrent server-assigned collision) raises
    ``psycopg.errors.UniqueViolation``, which the handler maps to a 409
    ``AlreadyProcessed``. Prior versions are never touched — creating a version
    cannot mutate them by construction.

    ``environment`` defaults to ``dev`` (direct authoring is dev-only; the Cedar
    forbid rejects ``test``/``prod``). ``valid_from``/``valid_to`` are the
    effective dates (nullable = unbounded; the window is validated at the
    boundary).
    """
    if version is None:
        max_rows = _rows_of(
            conn.execute(_SELECT_MAX_VERSION, (family_key, environment))
        )
        max_existing = int(max_rows[0][0]) if max_rows else 0
        version = max_existing + 1

    spec_id = uuid.uuid4()
    conn.execute(
        _INSERT_SPEC,
        (
            str(spec_id),
            family_key,
            family_name,
            version,
            name,
            description,
            "draft",
            environment,
            valid_from,
            valid_to,
            archetype_code,
            _modifiers_to_jsonb(modifiers),
        ),
    )
    for char in characteristics:
        conn.execute(_INSERT_CHARACTERISTIC, _characteristic_to_params(spec_id, char))
    for link in service_links:
        conn.execute(_INSERT_LINK, _link_to_params(spec_id, link))
    return load_specification(conn, str(spec_id)) or {}


# --------------------------------------------------------------------------
# Promotion apply / rollback primitives (design › Workflows B/C)
# --------------------------------------------------------------------------


def find_active_in_environment(
    conn: Executor, family_key: str, environment: str
) -> str | None:
    """The id of the family's ``active`` version in ``environment`` (the
    promotion's predecessor / rollback point), newest version first; None when
    the family has no active version there (its first promotion)."""
    rows = _rows_of(conn.execute(_SELECT_ACTIVE_IN_ENV, (family_key, environment, 1)))
    return str(rows[0][0]) if rows else None


def retire_version(conn: Executor, spec_id: str) -> int:
    """State-guarded ``active → retired`` swap; returns the rows changed (0 =
    the guard did not hold — the caller maps it to a 409, nothing changed)."""
    return _rowcount(conn.execute(_RETIRE_CONDITIONAL, (spec_id,)))


def reactivate_version(conn: Executor, spec_id: str) -> int:
    """State-guarded ``retired → active`` swap (the rollback point's internal
    re-activation — never a client lifecycle PATCH); returns the rows changed
    (0 = the guard did not hold — the caller maps it to a 409)."""
    return _rowcount(conn.execute(_REACTIVATE_CONDITIONAL, (spec_id,)))


def copy_specification(
    conn: Executor, source_spec_id: str, target_environment: str
) -> dict[str, Any] | None:
    """Copy a source version + its child rows into ``target_environment`` as a
    new version of the same family, immediately ``active`` (design › Workflows
    B). Returns the new version's dict (with children), or None when the source
    does not exist.

    The version number continues the target environment's numbering
    (``max(version_number)+1`` for ``(family_key, target_environment)`` — D2).
    The effective dates are copied verbatim (the content approved at promotion
    is exactly the content at creation time; a copied ``validTo`` that has
    passed is retired later by the expiry sweep). The source is **not** touched.
    """
    source_rows = _rows_of(conn.execute(_SELECT_SPEC_FULL, (source_spec_id,)))
    if not source_rows:
        return None
    row = source_rows[0]
    family_key = str(row[1])
    max_rows = _rows_of(
        conn.execute(_SELECT_MAX_VERSION, (family_key, target_environment))
    )
    version = (int(max_rows[0][0]) if max_rows else 0) + 1

    source_archetype = str(row[10]) if row[10] is not None else None
    source_modifiers = _jsonb_param(row[11])

    new_id = uuid.uuid4()
    conn.execute(
        _INSERT_SPEC,
        (
            str(new_id),
            family_key,
            str(row[2]),  # family_name
            version,
            str(row[4]),  # name
            row[5],  # description
            "active",  # lifecycle_status — a promoted copy is immediately active
            target_environment,
            row[8],  # valid_from (copied verbatim)
            row[9],  # valid_to (copied verbatim)
            source_archetype,  # archetype_code (copied verbatim, no registry read)
            source_modifiers,  # modifiers jsonb (copied verbatim)
        ),
    )
    # Copy the child rows (characteristics + service links) with new ids.
    for char_rows in _rows_of(conn.execute(_SELECT_CHARACTERISTICS, (source_spec_id,))):
        char = _characteristic_from_row(char_rows)
        conn.execute(_INSERT_CHARACTERISTIC, _characteristic_to_params(new_id, char))
    for link_rows in _rows_of(conn.execute(_SELECT_LINKS, (source_spec_id,))):
        link = _link_from_row(link_rows)
        conn.execute(_INSERT_LINK, _link_to_params(new_id, link))
    return load_specification(conn, str(new_id))


def load_spec_summary(conn: Executor, spec_id: str) -> dict[str, Any] | None:
    """Load a spec version's key fields **including ``family_key``** (the
    promotion source check needs the internal slug; the public ``_row_to_spec``
    deliberately drops it). Returns None when the version does not exist."""
    rows = _rows_of(conn.execute(_SELECT_SPEC_FULL, (spec_id,)))
    if not rows:
        return None
    row = rows[0]
    archetype = row[10]
    return {
        "id": str(row[0]),
        "family_key": str(row[1]),
        "family_name": str(row[2]),
        "version": int(row[3]),
        "name": str(row[4]),
        "description": row[5],
        "lifecycle_status": str(row[6]),
        "environment": str(row[7]) if row[7] is not None else "dev",
        "valid_from": row[8],
        "valid_to": row[9],
        "archetype": str(archetype) if archetype is not None else None,
        "modifiers": _modifiers_from_value(row[11]),
    }


def check_source_expired(conn: Executor, spec_id: str) -> datetime | None:
    """The approval-time ``valid_to`` re-check (TM-04): returns ``valid_to``
    when the source's window has closed per the database clock
    (``now() >= valid_to``), else None. The caller raises a 409
    ``SourceExpired`` naming the returned date."""
    rows = _rows_of(conn.execute(_SELECT_VALID_TO_PASSED, (spec_id,)))
    return rows[0][0] if rows else None


# --------------------------------------------------------------------------
# Audit-record reads (task 5.2 — read-only)
# --------------------------------------------------------------------------


def _jsonb(value: Any) -> Any:
    """A jsonb column value: the real DSQL connector deserializes jsonb to a
    Python object, the in-memory fake stores the writer's JSON string — parse
    the string so both read as an object."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _audit_row_to_record(row: tuple[Any, ...]) -> dict[str, Any]:
    """Map a ``product_catalog_audit_record`` row to its resource attributes
    (the handler adds ``href``/``@type``)."""
    return {
        "id": str(row[0]),
        "entityType": str(row[1]),
        "entityId": str(row[2]),
        "action": str(row[3]),
        "actorId": str(row[4]),
        "actorType": str(row[5]),
        "environment": str(row[6]),
        "correlationId": str(row[7]),
        "oldValues": _jsonb(row[8]),
        "newValues": _jsonb(row[9]),
        "context": _jsonb(row[10]),
        "recordedAt": _iso(row[11]),
    }


def list_audit_records(
    conn: Executor,
    *,
    entity_id: str | None,
    entity_type: str | None,
    action: str | None,
    actor_id: str | None,
    environment: str | None,
    offset: int,
    limit: int,
) -> tuple[int, list[dict[str, Any]]]:
    """One page of audit records (newest first by ``recordedAt``) plus the
    total count. The filters use fixed condition literals (values are
    parameters); ``fields=`` is **not** applied here — it is a post-query
    projection in the handler."""
    values: dict[str, Any] = {}
    if entity_id:
        values["entityId"] = entity_id
    if entity_type:
        values["entityType"] = entity_type
    if action:
        values["action"] = action
    if actor_id:
        values["actorId"] = actor_id
    if environment:
        values["environment"] = environment
    conditions = [
        _AUDIT_CONDITIONS[key] for key in _AUDIT_CONDITION_ORDER if key in values
    ]
    params: tuple[Any, ...] = tuple(
        values[key] for key in _AUDIT_CONDITION_ORDER if key in values
    )
    where = " WHERE " + " AND ".join(conditions) if conditions else ""

    count_rows = _rows_of(conn.execute(_AUDIT_COUNT_BASE + where, params))
    total = int(count_rows[0][0]) if count_rows else 0
    rows = _rows_of(
        conn.execute(
            _AUDIT_SELECT_BASE + where + _AUDIT_ORDER_BY + _AUDIT_LIMIT_OFFSET,
            params + (limit, offset),
        )
    )
    return total, [_audit_row_to_record(row) for row in rows]


def load_audit_record(conn: Executor, record_id: str) -> dict[str, Any] | None:
    """Load one audit record, or None."""
    rows = _rows_of(conn.execute(_AUDIT_SELECT_BY_ID, (record_id,)))
    return _audit_row_to_record(rows[0]) if rows else None


def query_expired_batch(
    conn: Executor, cursor: str | None, limit: int
) -> list[dict[str, Any]]:
    """One keyset-paginated batch of the expired ``active`` versions (task 8.1).

    ``cursor`` is the keyset cursor (``id > cursor``); **None (or empty) for the
    first batch** — the first page omits the ``id >`` predicate, because an
    empty string is not a valid uuid on real DSQL. ``limit`` the batch size.
    Returns the candidates with the fields the retire-one transaction needs
    (id, name, version, family_name, environment).
    Retirement never alters content — the caller writes no child rows.
    """
    if cursor:
        rows = _rows_of(conn.execute(_SELECT_EXPIRED_BATCH, (cursor, limit)))
    else:
        rows = _rows_of(conn.execute(_SELECT_EXPIRED_FIRST_BATCH, (limit,)))
    return [
        {
            "id": str(row[0]),
            "name": str(row[1]),
            "version": int(row[2]),
            "family_name": str(row[3]),
            "environment": str(row[4]) if row[4] is not None else "dev",
        }
        for row in rows
    ]


# --------------------------------------------------------------------------
# Update work functions (design §3.5)
# --------------------------------------------------------------------------


def update_lifecycle_status(conn: Executor, spec_id: str, new_status: str) -> None:
    """Set ``lifecycle_status`` (the transition mechanism; caller validated)."""
    conn.execute(_UPDATE_LIFECYCLE, (new_status, spec_id))


def update_specification_content(
    conn: Executor,
    spec_id: str,
    *,
    name: str | None,
    description: str | None,
    characteristics: list[dict[str, Any]] | None,
    service_links: list[dict[str, Any]] | None,
    archetype_code: str | None = None,
    modifiers: list[dict[str, Any]] | None = None,
) -> None:
    """Apply a content edit (draft/test only; caller validated the state).

    ``name``/``description`` update the spec row; ``characteristics`` and
    ``serviceLinks`` are **replaced wholesale** when present (merge-patch
    array semantics — design §3.5): the child rows are deleted and re-inserted
    in the same transaction.

    The declaration is a content field too: an ``archetype_code`` or
    ``modifiers`` argument updates that side of the declaration; the
    ``modifiers`` array is replaced wholesale and stored normalised (sorted by
    modifier code) in the jsonb column. ``None`` leaves that side unchanged.
    """
    content_changed = False
    if name is not None and description is not None:
        conn.execute(_UPDATE_CONTENT_BOTH, (name, description, spec_id))
        content_changed = True
    elif name is not None:
        conn.execute(_UPDATE_CONTENT_NAME, (name, spec_id))
        content_changed = True
    elif description is not None:
        conn.execute(_UPDATE_CONTENT_DESCRIPTION, (description, spec_id))
        content_changed = True

    if archetype_code is not None and modifiers is not None:
        conn.execute(
            _UPDATE_DECLARATION,
            (archetype_code, _modifiers_to_jsonb(modifiers), spec_id),
        )
        content_changed = True
    elif archetype_code is not None:
        conn.execute(_UPDATE_ARCHETYPE, (archetype_code, spec_id))
        content_changed = True
    elif modifiers is not None:
        conn.execute(_UPDATE_MODIFIERS, (_modifiers_to_jsonb(modifiers), spec_id))
        content_changed = True

    if not content_changed:
        # Only child arrays changed — still touch updated_at.
        conn.execute(_UPDATE_CONTENT_TOUCH, (spec_id,))

    if characteristics is not None:
        conn.execute(_DELETE_CHARACTERISTICS, (spec_id,))
        for char in characteristics:
            conn.execute(
                _INSERT_CHARACTERISTIC,
                _characteristic_to_params(uuid.UUID(spec_id), char),
            )
    if service_links is not None:
        conn.execute(_DELETE_LINKS, (spec_id,))
        for link in service_links:
            conn.execute(_INSERT_LINK, _link_to_params(uuid.UUID(spec_id), link))


def update_spec_effective_dates(
    conn: Executor,
    spec_id: str,
    valid_from: datetime | None,
    valid_to: datetime | None,
) -> None:
    """Set the effective dates (caller validated the state + the window).

    Editable only while the version is ``draft``/``test`` (the handler rejects a
    change on ``active``/``retired`` with a 409 before reaching here).
    """
    conn.execute(_UPDATE_EFFECTIVE_DATES, (valid_from, valid_to, spec_id))


def check_activation_gate(conn: Executor, spec_id: str) -> datetime | None:
    """The ``test → active`` activation gate (design D6).

    Returns ``valid_from`` when the gate **blocks** — ``now() < valid_from`` per
    the database clock (single clock) — else ``None``. The comparison runs in
    SQL (``valid_from > now()``), so the database is the only clock. The caller
    raises a 409 ``NotYetEffective`` naming the returned date; state is unchanged
    and no event is written (the caller never reaches the apply step).
    """
    rows = _rows_of(conn.execute(_SELECT_VALID_FROM_FUTURE, (spec_id,)))
    return rows[0][0] if rows else None


def load_spec_environment(conn: Executor, spec_id: str) -> str:
    """Read-only pre-read of the stored version's environment (Cedar context).

    An **unknown id returns ``"dev"``** so ``authorize`` passes and the
    transactional load returns 404 — the delivered validation order is
    preserved (the pre-read never reveals existence). This is a side-effect-free
    read; it never writes.
    """
    rows = _rows_of(conn.execute(_SELECT_ENVIRONMENT, (spec_id,)))
    if not rows or rows[0][0] is None:
        return "dev"
    return str(rows[0][0])


def add_service_link(conn: Executor, spec_id: str, link: dict[str, Any]) -> None:
    """Insert one service-link child row (caller validated the shape)."""
    conn.execute(_INSERT_LINK, _link_to_params(uuid.UUID(spec_id), link))


# --------------------------------------------------------------------------
# Delete work function (design §3.4)
# --------------------------------------------------------------------------


def delete_specification(conn: Executor, spec_id: str) -> None:
    """Delete an unreferenced, non-active version — guards in this transaction.

    Raises:

    - 404 ``NotFound`` when the version does not exist;
    - 409 ``StateConflict`` when it is ``active`` (retire it instead —
      deletion is not the path for sellable specifications);
    - 409 ``StateConflict`` when a ``product_spec_usage`` row references it
      (the version stays readable).

    On success the child rows are removed **explicitly** (no FK-cascade
    reliance) and the version row deleted, all in this transaction.
    """
    status_rows = _rows_of(conn.execute(_SELECT_SPEC_STATUS, (spec_id,)))
    if not status_rows:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    if str(status_rows[0][0]) == "active":
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message="Active versions cannot be deleted; retire the version instead",
        )
    usage_rows = _rows_of(conn.execute(_COUNT_USAGE, (spec_id,)))
    if usage_rows and int(usage_rows[0][0]) > 0:
        raise TmfApiError(
            TmfErrorKind.STATE_CONFLICT,
            reason="StateConflict",
            message="Specification is referenced by an order and cannot be deleted",
        )
    conn.execute(_DELETE_CHARACTERISTICS, (spec_id,))
    conn.execute(_DELETE_LINKS, (spec_id,))
    conn.execute(_DELETE_SPEC, (spec_id,))


# --------------------------------------------------------------------------
# Outbox publish marking (design §5)
# --------------------------------------------------------------------------


def mark_outbox_published(conn: Executor, row_id: str) -> None:
    """Conditional ``published_at`` update — publisher/sweeper races are
    effect-free (a no-op means the other side won; consumers dedupe on
    ``eventId``)."""
    conn.execute(_MARK_OUTBOX_PUBLISHED, (row_id,))
