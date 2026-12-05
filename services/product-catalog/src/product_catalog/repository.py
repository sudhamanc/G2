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
    "create_specification",
    "delete_specification",
    "list_specifications",
    "load_specification",
    "mark_outbox_published",
    "update_lifecycle_status",
    "update_specification_content",
]

# --------------------------------------------------------------------------
# SQL statement literals (fixed; values are always parameters)
# --------------------------------------------------------------------------

_SPEC_COLUMNS = (
    "id, family_key, family_name, version_number, name, description, "
    "lifecycle_status, created_at, updated_at"
)

_INSERT_SPEC = (
    "INSERT INTO product_specification "
    "(id, family_key, family_name, version_number, name, description, "
    "lifecycle_status) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s)"
)

_SELECT_SPEC_BY_ID = f"SELECT {_SPEC_COLUMNS} FROM product_specification WHERE id = %s"

_SELECT_MAX_VERSION = (
    "SELECT COALESCE(MAX(version_number), 0) FROM product_specification "
    "WHERE family_key = %s"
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

# Collection filters: fixed condition literals (values are parameters), joined
# with AND in a fixed evaluation order so the SQL shape is deterministic.
_COUNT_BASE = "SELECT COUNT(*) FROM product_specification"
_SELECT_SPEC_BASE = f"SELECT {_SPEC_COLUMNS} FROM product_specification"
_LIST_CONDITIONS: dict[str, str] = {
    "lifecycleStatus": "lifecycle_status = %s",
    "name": "name = %s",
}
_LIST_CONDITION_ORDER: tuple[str, ...] = ("lifecycleStatus", "name")
_LIST_ORDER_BY = " ORDER BY created_at"
_LIST_LIMIT_OFFSET = " LIMIT %s OFFSET %s"

_MARK_OUTBOX_PUBLISHED = (
    "UPDATE product_catalog_outbox SET published_at = now() "
    "WHERE id = %s AND published_at IS NULL"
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


def _row_to_spec(row: tuple[Any, ...]) -> dict[str, Any]:
    """Map a ``product_specification`` row to its resource attributes.

    The internal ``family_key`` slug is **not** exposed (design §1: orders cite
    a version id; no consumer needs the key).
    """
    return {
        "id": str(row[0]),
        "family_name": str(row[2]),
        "version": int(row[3]),
        "name": str(row[4]),
        "description": row[5],
        "lifecycle_status": str(row[6]),
        "created_at": _iso(row[7]),
        "updated_at": _iso(row[8]),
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
    offset: int,
    limit: int,
) -> tuple[int, list[dict[str, Any]]]:
    """One page of the collection plus the total count.

    The ``lifecycleStatus``/``name`` filters use fixed condition literals
    (values are parameters); ``fields=`` is **not** applied here — it is a
    post-query projection in the handler and never reaches the SQL text.
    """
    values: dict[str, Any] = {}
    if lifecycle_status:
        values["lifecycleStatus"] = lifecycle_status
    if name:
        values["name"] = name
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
) -> dict[str, Any]:
    """Insert a new draft version (spec row + children) in one transaction.

    The version number is ``version ?? max(version_number)+1`` **computed
    inside this transaction** (design §3.2). A ``UNIQUE(family_key,
    version_number)`` violation (explicit-version conflict or a concurrent
    server-assigned collision) raises ``psycopg.errors.UniqueViolation``,
    which the handler maps to a 409 ``AlreadyProcessed``. Prior versions are
    never touched — creating a version cannot mutate them by construction.
    """
    if version is None:
        max_rows = _rows_of(conn.execute(_SELECT_MAX_VERSION, (family_key,)))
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
        ),
    )
    for char in characteristics:
        conn.execute(_INSERT_CHARACTERISTIC, _characteristic_to_params(spec_id, char))
    for link in service_links:
        conn.execute(_INSERT_LINK, _link_to_params(spec_id, link))
    return load_specification(conn, str(spec_id)) or {}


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
) -> None:
    """Apply a content edit (draft/test only; caller validated the state).

    ``name``/``description`` update the spec row; ``characteristics`` and
    ``serviceLinks`` are **replaced wholesale** when present (merge-patch
    array semantics — design §3.5): the child rows are deleted and re-inserted
    in the same transaction.
    """
    if name is not None and description is not None:
        conn.execute(_UPDATE_CONTENT_BOTH, (name, description, spec_id))
    elif name is not None:
        conn.execute(_UPDATE_CONTENT_NAME, (name, spec_id))
    elif description is not None:
        conn.execute(_UPDATE_CONTENT_DESCRIPTION, (description, spec_id))
    else:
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
