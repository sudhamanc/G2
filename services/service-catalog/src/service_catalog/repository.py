"""Parameterized SQL work functions and the OCC unit of work (design › Data model).

Every statement is a fixed literal with ``%s`` placeholders; values are only ever
parameters (AGENTS.md §8.4). Optional collection filters use fixed condition
literals joined with ``AND`` in a fixed order, so the SQL shape is deterministic
for a given set of present filters. ``fields=`` is a post-query projection done
by the handlers and never reaches SQL.

Concurrency (design › Guard rows, D9). DSQL is snapshot-isolated, so every
transaction that depends on an invariant must **write a shared row**:

* **G1** rule head — activation/retirement upserts ``rule_head[psv]`` first;
* **G2** ``UPDATE service_catalog_spec SET row_version = row_version + 1 WHERE
  id = ANY(targets) AND lifecycle_status = 'active'`` on rule activation;
* **G3** pattern/spec ``row_version`` bumps on attach, create and delete.

``Repository.run`` re-runs the *whole* unit of work (reads included) on
``40001``/``OC000`` so domain checks see the new snapshot. There are no foreign
keys (DSQL): child rows are removed explicitly and referential rules are checked
inside the same transaction.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any, Protocol

import psycopg.errors
from galaxy_common import db
from galaxy_common.db import (
    ConnectionProvider,
    Executor,
    OccExhaustedError,
    RetryPolicy,
)
from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = [
    "DRY_RUN_RETENTION",
    "OCC_RETRY",
    "Repository",
    "UnitListener",
    "activate_rule",
    "attach_pattern",
    "create_pattern",
    "create_rule",
    "create_spec",
    "delete_pattern",
    "delete_rule",
    "delete_spec",
    "detach_pattern",
    "find_active_rule",
    "has_dry_run",
    "list_patterns",
    "list_rules",
    "list_specs",
    "load_characteristics",
    "load_pattern",
    "load_rule",
    "load_spec",
    "mark_outbox_published",
    "pattern_referrer",
    "record_dry_run",
    "replace_characteristics",
    "retire_rule",
    "rule_referrer_of_spec",
    "set_pattern_lifecycle",
    "set_spec_lifecycle",
    "update_pattern_content",
    "update_rule_content",
    "update_spec_content",
]

#: Design › OCC hot spots: ≤ 5 attempts, full jitter, base 25 ms ×2, cap 400 ms.
OCC_RETRY = RetryPolicy(max_attempts=5, base_delay_s=0.025, max_delay_s=0.4)

#: TM-SC-4: dry-run rows kept per pattern.
DRY_RUN_RETENTION = 3

type Row = tuple[Any, ...]
type Doc = dict[str, Any]


# --------------------------------------------------------------------------
# Unit of work
# --------------------------------------------------------------------------


class UnitListener(Protocol):
    """Lifecycle callbacks of a unit of work (see :meth:`Repository.add_listener`)."""

    def attempt_started(self) -> None: ...

    def committed(self) -> None: ...

    def aborted(self) -> None: ...


class Repository:
    """Unit-of-work wrapper over :func:`galaxy_common.db.transaction`.

    ``run(work)`` executes ``work(conn)`` in one transaction and re-runs the
    **entire** callable on OCC conflicts. Exhaustion maps to
    ``503 ServiceUnavailable`` with nothing committed.
    """

    def __init__(
        self,
        provider: ConnectionProvider | None = None,
        *,
        retry: RetryPolicy = OCC_RETRY,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._provider = provider
        self._retry = retry
        self._sleep = sleep
        self._listeners: list[UnitListener] = []

    def add_listener(self, listener: UnitListener) -> None:
        """Observe attempts, commits and aborts (the event sink publishes on commit)."""
        self._listeners.append(listener)

    def run[T](self, work: Callable[[Executor], T]) -> T:
        def attempt(conn: Executor) -> T:
            for listener in self._listeners:
                listener.attempt_started()  # an OCC retry discards the previous attempt's rows
            return work(conn)

        try:
            result = db.transaction(
                attempt, provider=self._provider, retry=self._retry, sleep=self._sleep
            )
        except BaseException as exc:
            for listener in self._listeners:
                listener.aborted()
            if isinstance(exc, OccExhaustedError):
                raise TmfApiError(
                    TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
                    reason="ServiceUnavailable",
                    message="The catalog is busy; retry the request",
                ) from exc
            raise
        for listener in self._listeners:
            listener.committed()  # after commit only; must never raise
        return result


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _rows(result: Any) -> list[Row]:
    fetchall = getattr(result, "fetchall", None)
    if callable(fetchall):
        return [tuple(r) for r in fetchall()]
    if isinstance(result, (list, tuple)):
        return [tuple(r) for r in result]
    return []


def _rowcount(result: Any) -> int:
    count = getattr(result, "rowcount", None)
    return count if isinstance(count, int) else 0


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    return value.isoformat() if isinstance(value, datetime) else str(value)


def _opt_str(value: Any) -> str | None:
    return None if value is None else str(value)


def _jsonb(value: Any) -> Any:
    """Decode a jsonb value (psycopg returns objects; tolerate raw text)."""
    return json.loads(value) if isinstance(value, str) else value


def _state_conflict(message: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT, reason="StateConflict", message=message
    )


def _unknown_reference(message: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.VALIDATION, reason="UnknownReference", message=message
    )


def _already_processed(message: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT, reason="AlreadyProcessed", message=message
    )


def _where(
    conditions: dict[str, str], order: Sequence[str], values: dict[str, Any]
) -> tuple[str, tuple[Any, ...]]:
    present = [key for key in order if values.get(key) is not None]
    if not present:
        return "", ()
    clause = " WHERE " + " AND ".join(conditions[k] for k in present)
    return clause, tuple(values[k] for k in present)


_ORDER_PAGE = " ORDER BY created_at, id LIMIT %s OFFSET %s"


# --------------------------------------------------------------------------
# Service specifications (+ characteristics)
# --------------------------------------------------------------------------

_SPEC_COLUMNS = (
    "id, family_key, family_name, version_number, name, description, service_role, "
    "lifecycle_status, fulfillment_pattern_id, row_version, created_at, updated_at"
)
_SELECT_SPEC = f"SELECT {_SPEC_COLUMNS} FROM service_catalog_spec WHERE id = %s"
_SELECT_SPEC_MAX_VERSION = (
    "SELECT COALESCE(MAX(version_number), 0) FROM service_catalog_spec "
    "WHERE family_key = %s"
)
_INSERT_SPEC = (
    "INSERT INTO service_catalog_spec (id, family_key, family_name, version_number, "
    "name, description, service_role, lifecycle_status) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, 'draft')"
)
_SPEC_COUNT = "SELECT COUNT(*) FROM service_catalog_spec"
_SPEC_LIST = f"SELECT {_SPEC_COLUMNS} FROM service_catalog_spec"
_SPEC_CONDITIONS = {
    "lifecycle_status": "lifecycle_status = %s",
    "service_role": "service_role = %s",
    "family_key": "family_key = %s",
    "name": "name = %s",
}
_SPEC_CONDITION_ORDER = ("lifecycle_status", "service_role", "family_key", "name")
_UPDATE_SPEC_CONTENT = (
    "UPDATE service_catalog_spec SET name = COALESCE(%s, name), "
    "description = COALESCE(%s, description), row_version = row_version + 1, "
    "updated_at = now() WHERE id = %s"
)
_UPDATE_SPEC_LIFECYCLE = (
    "UPDATE service_catalog_spec SET lifecycle_status = %s, "
    "row_version = row_version + 1, updated_at = now() "
    "WHERE id = %s AND lifecycle_status = %s"
)
_DELETE_SPEC = "DELETE FROM service_catalog_spec WHERE id = %s"

_CHAR_COLUMNS = "name, value_type, required, min_value, max_value, allowed_values"
_SELECT_CHARS = (
    f"SELECT {_CHAR_COLUMNS} FROM service_catalog_characteristic "
    "WHERE spec_id = %s ORDER BY position"
)
_INSERT_CHAR = (
    "INSERT INTO service_catalog_characteristic (id, spec_id, position, name, "
    "value_type, required, min_value, max_value, allowed_values) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)"
)
_DELETE_CHARS = "DELETE FROM service_catalog_characteristic WHERE spec_id = %s"


def _spec_from_row(row: Row) -> Doc:
    return {
        "id": str(row[0]),
        "family_key": str(row[1]),
        "family_name": str(row[2]),
        "version_number": int(row[3]),
        "name": str(row[4]),
        "description": row[5],
        "service_role": str(row[6]),
        "lifecycle_status": str(row[7]),
        "fulfillment_pattern_id": _opt_str(row[8]),
        "row_version": int(row[9]),
        "created_at": _iso(row[10]),
        "updated_at": _iso(row[11]),
    }


def load_characteristics(conn: Executor, spec_id: str) -> list[Doc]:
    """Characteristic definitions of one spec version in declared order."""
    return [
        {
            "name": str(r[0]),
            "value_type": str(r[1]),
            "required": bool(r[2]),
            "min_value": r[3],
            "max_value": r[4],
            "allowed_values": _jsonb(r[5]),
        }
        for r in _rows(conn.execute(_SELECT_CHARS, (spec_id,)))
    ]


def replace_characteristics(
    conn: Executor, spec_id: str, characteristics: Sequence[Doc]
) -> None:
    """Replace the characteristic rows wholesale (merge-patch array semantics)."""
    conn.execute(_DELETE_CHARS, (spec_id,))
    for position, char in enumerate(characteristics):
        allowed = char.get("allowed_values")
        conn.execute(
            _INSERT_CHAR,
            (
                str(uuid.uuid4()),
                spec_id,
                position,
                char["name"],
                char["value_type"],
                bool(char.get("required", False)),
                char.get("min_value"),
                char.get("max_value"),
                None if allowed is None else json.dumps(allowed),
            ),
        )


def load_spec(
    conn: Executor, spec_id: str, *, with_characteristics: bool = True
) -> Doc | None:
    """One spec version (optionally with characteristics), or ``None``."""
    rows = _rows(conn.execute(_SELECT_SPEC, (spec_id,)))
    if not rows:
        return None
    spec = _spec_from_row(rows[0])
    if with_characteristics:
        spec["characteristics"] = load_characteristics(conn, spec_id)
    return spec


def list_specs(
    conn: Executor,
    *,
    lifecycle_status: str | None = None,
    service_role: str | None = None,
    family_key: str | None = None,
    name: str | None = None,
    offset: int,
    limit: int,
) -> tuple[int, list[Doc]]:
    """One page (``created_at, id``) and the ``count(*)`` of the same filter."""
    where, params = _where(
        _SPEC_CONDITIONS,
        _SPEC_CONDITION_ORDER,
        {
            "lifecycle_status": lifecycle_status,
            "service_role": service_role,
            "family_key": family_key,
            "name": name,
        },
    )
    total_rows = _rows(conn.execute(_SPEC_COUNT + where, params))
    total = int(total_rows[0][0]) if total_rows else 0
    rows = _rows(
        conn.execute(_SPEC_LIST + where + _ORDER_PAGE, (*params, limit, offset))
    )
    return total, [_spec_from_row(r) for r in rows]


def create_spec(
    conn: Executor,
    *,
    family_key: str,
    family_name: str,
    version: int | None,
    name: str,
    description: str | None,
    service_role: str,
    characteristics: Sequence[Doc],
) -> Doc:
    """Insert a new draft version. ``version`` defaults to ``max+1`` computed in
    this transaction; a unique violation → 409 ``AlreadyProcessed``."""
    if version is None:
        max_rows = _rows(conn.execute(_SELECT_SPEC_MAX_VERSION, (family_key,)))
        version = (int(max_rows[0][0]) if max_rows else 0) + 1
    spec_id = str(uuid.uuid4())
    try:
        conn.execute(
            _INSERT_SPEC,
            (
                spec_id,
                family_key,
                family_name,
                version,
                name,
                description,
                service_role,
            ),
        )
    except psycopg.errors.UniqueViolation as exc:
        raise _already_processed(
            f"Version {version} already exists for family '{family_key}'"
        ) from exc
    replace_characteristics(conn, spec_id, characteristics)
    return load_spec(conn, spec_id) or {}


def update_spec_content(
    conn: Executor,
    spec_id: str,
    *,
    name: str | None,
    description: str | None,
    characteristics: Sequence[Doc] | None,
) -> None:
    """Content edit (state validated by the caller); bumps ``row_version``."""
    conn.execute(_UPDATE_SPEC_CONTENT, (name, description, spec_id))
    if characteristics is not None:
        replace_characteristics(conn, spec_id, characteristics)


def set_spec_lifecycle(conn: Executor, spec_id: str, *, current: str, new: str) -> None:
    """Compare-and-set transition; bumps ``row_version``. 0 rows → 409."""
    if _rowcount(conn.execute(_UPDATE_SPEC_LIFECYCLE, (new, spec_id, current))) != 1:
        raise _state_conflict(f"Specification is no longer {current}")


def delete_spec(conn: Executor, spec_id: str) -> None:
    """Delete an unreferenced ``draft``/``test`` version (guards in-transaction).

    404 unknown; 409 when ``active``/``retired`` or when a draft/active rule target
    or any pattern references it (the first referrer is named).
    """
    spec = load_spec(conn, spec_id, with_characteristics=False)
    if spec is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    if spec["lifecycle_status"] not in ("draft", "test"):
        raise _state_conflict(
            f"Only draft or test versions can be deleted (current: {spec['lifecycle_status']})"
        )
    rule = rule_referrer_of_spec(conn, spec_id, states=("draft", "active"))
    if rule is not None:
        raise _state_conflict(
            f"Specification is a target of {rule['lifecycle_status']} decomposition "
            f"rule {rule['id']}"
        )
    pattern = _first_pattern_of_spec(conn, spec_id)
    if pattern is not None:
        raise _state_conflict(
            f"Specification has fulfillment pattern {pattern['id']} ({pattern['lifecycle_status']})"
        )
    conn.execute(_DELETE_CHARS, (spec_id,))
    conn.execute(_DELETE_SPEC, (spec_id,))


# --------------------------------------------------------------------------
# Fulfillment patterns and dry runs
# --------------------------------------------------------------------------

_PATTERN_COLUMNS = (
    "id, spec_id, version_number, name, description, lifecycle_status, dsl_version, "
    "step_count, content, content_sha256, row_version, created_at, updated_at"
)
_SELECT_PATTERN = (
    f"SELECT {_PATTERN_COLUMNS} FROM service_catalog_pattern WHERE id = %s"
)
_PATTERN_COUNT = "SELECT COUNT(*) FROM service_catalog_pattern"
_PATTERN_LIST = f"SELECT {_PATTERN_COLUMNS} FROM service_catalog_pattern"
_PATTERN_CONDITIONS = {
    "spec_id": "spec_id = %s",
    "lifecycle_status": "lifecycle_status = %s",
}
_PATTERN_CONDITION_ORDER = ("spec_id", "lifecycle_status")
_SELECT_PATTERN_MAX_VERSION = (
    "SELECT COALESCE(MAX(version_number), 0) FROM service_catalog_pattern "
    "WHERE spec_id = %s"
)
_INSERT_PATTERN = (
    "INSERT INTO service_catalog_pattern (id, spec_id, version_number, name, "
    "description, lifecycle_status, dsl_version, step_count, content, content_sha256) "
    "VALUES (%s, %s, %s, %s, %s, 'draft', %s, %s, %s::jsonb, %s)"
)
_BUMP_SPEC = (
    "UPDATE service_catalog_spec SET row_version = row_version + 1, "
    "updated_at = now() WHERE id = %s"
)
_UPDATE_PATTERN_CONTENT = (
    "UPDATE service_catalog_pattern SET name = COALESCE(%s, name), "
    "description = COALESCE(%s, description), dsl_version = %s, step_count = %s, "
    "content = %s::jsonb, content_sha256 = %s, row_version = row_version + 1, "
    "updated_at = now() WHERE id = %s"
)
_UPDATE_PATTERN_META = (
    "UPDATE service_catalog_pattern SET name = COALESCE(%s, name), "
    "description = COALESCE(%s, description), row_version = row_version + 1, "
    "updated_at = now() WHERE id = %s"
)
_UPDATE_PATTERN_LIFECYCLE = (
    "UPDATE service_catalog_pattern SET lifecycle_status = %s, "
    "row_version = row_version + 1, updated_at = now() "
    "WHERE id = %s AND lifecycle_status = %s"
)
_BUMP_PATTERN = (
    "UPDATE service_catalog_pattern SET row_version = row_version + 1, "
    "updated_at = now() WHERE id = %s"
)
_DELETE_PATTERN = "DELETE FROM service_catalog_pattern WHERE id = %s"
_FIRST_PATTERN_OF_SPEC = (
    "SELECT id, lifecycle_status FROM service_catalog_pattern WHERE spec_id = %s "
    "ORDER BY created_at, id LIMIT 1"
)
_FIRST_SPEC_POINTING_AT = (
    "SELECT id FROM service_catalog_spec WHERE fulfillment_pattern_id = %s "
    "ORDER BY created_at, id LIMIT 1"
)
_ATTACH_SPEC = (
    "UPDATE service_catalog_spec SET fulfillment_pattern_id = %s, "
    "row_version = row_version + 1, updated_at = now() "
    "WHERE id = %s AND lifecycle_status = 'active'"
)
_DETACH_SPEC = (
    "UPDATE service_catalog_spec SET fulfillment_pattern_id = NULL, "
    "row_version = row_version + 1, updated_at = now() "
    "WHERE id = %s AND lifecycle_status = 'active'"
)

_UPSERT_DRY_RUN = (
    "INSERT INTO service_catalog_dry_run (id, pattern_id, content_sha256, created_by) "
    "VALUES (%s, %s, %s, %s) ON CONFLICT (pattern_id, content_sha256) "
    "DO UPDATE SET created_by = EXCLUDED.created_by, created_at = now()"
)
# Fallback documented in design G1 for releases without ON CONFLICT … DO UPDATE:
# SELECT the (pattern_id, hash) row then INSERT or UPDATE — both write the key.
_PRUNE_DRY_RUNS = (
    "DELETE FROM service_catalog_dry_run WHERE pattern_id = %s AND id NOT IN "
    "(SELECT id FROM service_catalog_dry_run WHERE pattern_id = %s "
    "ORDER BY created_at DESC, id DESC LIMIT %s)"
)
_SELECT_DRY_RUN = (
    "SELECT id FROM service_catalog_dry_run WHERE pattern_id = %s "
    "AND content_sha256 = %s LIMIT 1"
)
_DELETE_DRY_RUNS = "DELETE FROM service_catalog_dry_run WHERE pattern_id = %s"


def _pattern_from_row(row: Row) -> Doc:
    return {
        "id": str(row[0]),
        "spec_id": str(row[1]),
        "version_number": int(row[2]),
        "name": row[3],
        "description": row[4],
        "lifecycle_status": str(row[5]),
        "dsl_version": str(row[6]),
        "step_count": int(row[7]),
        "content": _jsonb(row[8]),
        "content_sha256": str(row[9]),
        "row_version": int(row[10]),
        "created_at": _iso(row[11]),
        "updated_at": _iso(row[12]),
    }


def load_pattern(conn: Executor, pattern_id: str) -> Doc | None:
    rows = _rows(conn.execute(_SELECT_PATTERN, (pattern_id,)))
    return _pattern_from_row(rows[0]) if rows else None


def list_patterns(
    conn: Executor,
    *,
    spec_id: str | None = None,
    lifecycle_status: str | None = None,
    offset: int,
    limit: int,
) -> tuple[int, list[Doc]]:
    where, params = _where(
        _PATTERN_CONDITIONS,
        _PATTERN_CONDITION_ORDER,
        {"spec_id": spec_id, "lifecycle_status": lifecycle_status},
    )
    total_rows = _rows(conn.execute(_PATTERN_COUNT + where, params))
    total = int(total_rows[0][0]) if total_rows else 0
    rows = _rows(
        conn.execute(_PATTERN_LIST + where + _ORDER_PAGE, (*params, limit, offset))
    )
    return total, [_pattern_from_row(r) for r in rows]


def create_pattern(
    conn: Executor,
    *,
    spec_id: str,
    name: str | None,
    description: str | None,
    dsl_version: str,
    step_count: int,
    content: Doc,
    content_sha256: str,
) -> Doc:
    """Insert pattern ``max+1`` for the spec (G3: bumps the spec row).

    Unknown spec → 400 ``UnknownReference``; retired spec → 409.
    """
    spec = load_spec(conn, spec_id, with_characteristics=False)
    if spec is None:
        raise _unknown_reference(f"Service specification {spec_id} not found")
    if spec["lifecycle_status"] == "retired":
        raise _state_conflict(f"Service specification {spec_id} is retired")
    max_rows = _rows(conn.execute(_SELECT_PATTERN_MAX_VERSION, (spec_id,)))
    version = (int(max_rows[0][0]) if max_rows else 0) + 1
    pattern_id = str(uuid.uuid4())
    try:
        conn.execute(
            _INSERT_PATTERN,
            (
                pattern_id,
                spec_id,
                version,
                name,
                description,
                dsl_version,
                step_count,
                json.dumps(content),
                content_sha256,
            ),
        )
    except psycopg.errors.UniqueViolation as exc:
        raise _already_processed(
            f"Pattern version {version} already exists for specification {spec_id}"
        ) from exc
    conn.execute(_BUMP_SPEC, (spec_id,))
    return load_pattern(conn, pattern_id) or {}


def update_pattern_content(
    conn: Executor,
    pattern_id: str,
    *,
    name: str | None,
    description: str | None,
    content: Doc | None,
    dsl_version: str | None = None,
    step_count: int | None = None,
    content_sha256: str | None = None,
) -> None:
    """Edit name/description and optionally replace the canonical content.

    Always bumps ``row_version`` so a concurrent publish conflicts (CT-5).
    """
    if content is None:
        conn.execute(_UPDATE_PATTERN_META, (name, description, pattern_id))
        return
    conn.execute(
        _UPDATE_PATTERN_CONTENT,
        (
            name,
            description,
            dsl_version,
            step_count,
            json.dumps(content),
            content_sha256,
            pattern_id,
        ),
    )


def set_pattern_lifecycle(
    conn: Executor, pattern_id: str, *, current: str, new: str
) -> None:
    if (
        _rowcount(conn.execute(_UPDATE_PATTERN_LIFECYCLE, (new, pattern_id, current)))
        != 1
    ):
        raise _state_conflict(f"Pattern is no longer {current}")


def pattern_referrer(conn: Executor, pattern_id: str) -> str | None:
    """Id of the first spec whose ``fulfillment_pattern_id`` is this pattern."""
    rows = _rows(conn.execute(_FIRST_SPEC_POINTING_AT, (pattern_id,)))
    return str(rows[0][0]) if rows else None


def _first_pattern_of_spec(conn: Executor, spec_id: str) -> Doc | None:
    rows = _rows(conn.execute(_FIRST_PATTERN_OF_SPEC, (spec_id,)))
    if not rows:
        return None
    return {"id": str(rows[0][0]), "lifecycle_status": str(rows[0][1])}


def delete_pattern(conn: Executor, pattern_id: str) -> None:
    """Delete a ``draft``/``test`` pattern and its dry-run rows; bumps the spec (G3)."""
    pattern = load_pattern(conn, pattern_id)
    if pattern is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    if pattern["lifecycle_status"] not in ("draft", "test"):
        raise _state_conflict(
            f"Only draft or test patterns can be deleted (current: {pattern['lifecycle_status']})"
        )
    referrer = pattern_referrer(conn, pattern_id)
    if referrer is not None:
        raise _state_conflict(
            f"Pattern is referenced by service specification {referrer}"
        )
    conn.execute(_DELETE_DRY_RUNS, (pattern_id,))
    conn.execute(_DELETE_PATTERN, (pattern_id,))
    conn.execute(_BUMP_SPEC, (pattern["spec_id"],))


def attach_pattern(conn: Executor, spec_id: str, pattern_id: str) -> None:
    """Point an ``active`` spec at a ``published`` pattern of the same spec (G3).

    Reads both rows, **bumps the pattern row** (so a concurrent retire/edit
    conflicts) and writes the spec pointer.
    """
    spec = load_spec(conn, spec_id, with_characteristics=False)
    if spec is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    pattern = load_pattern(conn, pattern_id)
    if pattern is None:
        raise _unknown_reference(f"Fulfillment pattern {pattern_id} not found")
    if pattern["spec_id"] != spec_id:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidPatternReference",
            message=(
                f"Pattern {pattern_id} belongs to service specification "
                f"{pattern['spec_id']}, not {spec_id}"
            ),
        )
    if pattern["lifecycle_status"] != "published":
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidPatternReference",
            message=f"Pattern {pattern_id} is {pattern['lifecycle_status']}, not published",
        )
    if spec["lifecycle_status"] != "active":
        raise _state_conflict(
            f"Service specification {spec_id} is {spec['lifecycle_status']}, not active"
        )
    conn.execute(_BUMP_PATTERN, (pattern_id,))
    if _rowcount(conn.execute(_ATTACH_SPEC, (pattern_id, spec_id))) != 1:
        raise _state_conflict(f"Service specification {spec_id} is not active")


def detach_pattern(conn: Executor, spec_id: str) -> None:
    """Clear the pattern pointer of an ``active`` spec (bumps the spec row)."""
    spec = load_spec(conn, spec_id, with_characteristics=False)
    if spec is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    if spec["lifecycle_status"] != "active":
        raise _state_conflict(
            f"Service specification {spec_id} is {spec['lifecycle_status']}, not active"
        )
    conn.execute(_DETACH_SPEC, (spec_id,))


def has_dry_run(conn: Executor, pattern_id: str, content_sha256: str) -> bool:
    """True when a successful dry run exists for exactly this content hash."""
    return bool(_rows(conn.execute(_SELECT_DRY_RUN, (pattern_id, content_sha256))))


def record_dry_run(
    conn: Executor, pattern_id: str, content_sha256: str, created_by: str
) -> None:
    """Upsert the (pattern, hash) row and prune to the 3 most recent (TM-SC-4)."""
    conn.execute(
        _UPSERT_DRY_RUN, (str(uuid.uuid4()), pattern_id, content_sha256, created_by)
    )
    conn.execute(_PRUNE_DRY_RUNS, (pattern_id, pattern_id, DRY_RUN_RETENTION))


# --------------------------------------------------------------------------
# Decomposition rules (+ targets, rule head guard row)
# --------------------------------------------------------------------------

_RULE_COLUMNS = (
    "id, product_spec_id, version_number, lifecycle_status, condition_version, "
    "condition, row_version, created_at, updated_at"
)
_SELECT_RULE = f"SELECT {_RULE_COLUMNS} FROM service_catalog_rule WHERE id = %s"
_RULE_COUNT = "SELECT COUNT(*) FROM service_catalog_rule"
_RULE_LIST = f"SELECT {_RULE_COLUMNS} FROM service_catalog_rule"
_RULE_CONDITIONS = {
    "product_spec_id": "product_spec_id = %s",
    "lifecycle_status": "lifecycle_status = %s",
}
_RULE_CONDITION_ORDER = ("product_spec_id", "lifecycle_status")
_SELECT_RULE_MAX_VERSION = (
    "SELECT COALESCE(MAX(version_number), 0) FROM service_catalog_rule "
    "WHERE product_spec_id = %s"
)
_INSERT_RULE = (
    "INSERT INTO service_catalog_rule (id, product_spec_id, version_number, "
    "lifecycle_status, condition_version, condition) "
    "VALUES (%s, %s, %s, 'draft', %s, %s::jsonb)"
)
_UPDATE_RULE_CONTENT = (
    "UPDATE service_catalog_rule SET condition = %s::jsonb, "
    "row_version = row_version + 1, updated_at = now() "
    "WHERE id = %s AND lifecycle_status = 'draft'"
)
_TOUCH_RULE = (
    "UPDATE service_catalog_rule SET row_version = row_version + 1, "
    "updated_at = now() WHERE id = %s AND lifecycle_status = 'draft'"
)
_SET_RULE_STATE = (
    "UPDATE service_catalog_rule SET lifecycle_status = %s, "
    "row_version = row_version + 1, updated_at = now() "
    "WHERE id = %s AND lifecycle_status = %s"
)
_DELETE_RULE = "DELETE FROM service_catalog_rule WHERE id = %s"

_TARGET_COLUMNS = "spec_id, service_role, multiplicity, mappings, product_link_check"
_SELECT_TARGETS = (
    f"SELECT {_TARGET_COLUMNS} FROM service_catalog_rule_target "
    "WHERE rule_id = %s ORDER BY position"
)
_INSERT_TARGET = (
    "INSERT INTO service_catalog_rule_target (id, rule_id, position, spec_id, "
    "service_role, multiplicity, mappings, product_link_check) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s)"
)
_DELETE_TARGETS = "DELETE FROM service_catalog_rule_target WHERE rule_id = %s"

# G1 (design): first-ever concurrent inserts conflict on the PK; later ones on the row.
_UPSERT_HEAD = (
    "INSERT INTO service_catalog_rule_head (product_spec_id, active_rule_id, row_version) "
    "VALUES (%s, NULL, 0) ON CONFLICT (product_spec_id) DO UPDATE SET "
    "row_version = service_catalog_rule_head.row_version + 1, updated_at = now() "
    "RETURNING active_rule_id"
)
_SET_HEAD = (
    "UPDATE service_catalog_rule_head SET active_rule_id = %s, updated_at = now() "
    "WHERE product_spec_id = %s"
)
# G2 (design): every target must still be active and its row is written.
_GUARD_TARGET_SPECS = (
    "UPDATE service_catalog_spec SET row_version = row_version + 1, updated_at = now() "
    "WHERE id = ANY(%s::uuid[]) AND lifecycle_status = 'active'"
)
_ACTIVE_RULE_FOR = (
    "SELECT id FROM service_catalog_rule WHERE product_spec_id = %s "
    "AND lifecycle_status = 'active' ORDER BY version_number DESC LIMIT 1"
)
_RULE_REFERRER = (
    "SELECT r.id, r.lifecycle_status, r.product_spec_id, r.version_number "
    "FROM service_catalog_rule_target t JOIN service_catalog_rule r ON r.id = t.rule_id "
    "WHERE t.spec_id = %s AND r.lifecycle_status = ANY(%s::text[]) "
    "ORDER BY r.created_at, r.id LIMIT 1"
)


def _rule_from_row(row: Row) -> Doc:
    return {
        "id": str(row[0]),
        "product_spec_id": str(row[1]),
        "version_number": int(row[2]),
        "lifecycle_status": str(row[3]),
        "condition_version": str(row[4]),
        "condition": _jsonb(row[5]),
        "row_version": int(row[6]),
        "created_at": _iso(row[7]),
        "updated_at": _iso(row[8]),
    }


def _insert_targets(conn: Executor, rule_id: str, targets: Sequence[Doc]) -> None:
    for position, target in enumerate(targets):
        conn.execute(
            _INSERT_TARGET,
            (
                str(uuid.uuid4()),
                rule_id,
                position,
                target["spec_id"],
                target["service_role"],
                target["multiplicity"],
                json.dumps(target.get("mappings", [])),
                target["product_link_check"],
            ),
        )


def load_rule(conn: Executor, rule_id: str) -> Doc | None:
    """One rule with its targets in declared (evaluation) order."""
    rows = _rows(conn.execute(_SELECT_RULE, (rule_id,)))
    if not rows:
        return None
    rule = _rule_from_row(rows[0])
    rule["targets"] = [
        {
            "spec_id": str(t[0]),
            "service_role": str(t[1]),
            "multiplicity": str(t[2]),
            "mappings": _jsonb(t[3]),
            "product_link_check": str(t[4]),
        }
        for t in _rows(conn.execute(_SELECT_TARGETS, (rule_id,)))
    ]
    return rule


def list_rules(
    conn: Executor,
    *,
    product_spec_id: str | None = None,
    lifecycle_status: str | None = None,
    offset: int,
    limit: int,
) -> tuple[int, list[Doc]]:
    where, params = _where(
        _RULE_CONDITIONS,
        _RULE_CONDITION_ORDER,
        {"product_spec_id": product_spec_id, "lifecycle_status": lifecycle_status},
    )
    total_rows = _rows(conn.execute(_RULE_COUNT + where, params))
    total = int(total_rows[0][0]) if total_rows else 0
    rows = _rows(
        conn.execute(_RULE_LIST + where + _ORDER_PAGE, (*params, limit, offset))
    )
    rules = [_rule_from_row(r) for r in rows]
    for rule in rules:
        rule["targets"] = [
            {
                "spec_id": str(t[0]),
                "service_role": str(t[1]),
                "multiplicity": str(t[2]),
                "mappings": _jsonb(t[3]),
                "product_link_check": str(t[4]),
            }
            for t in _rows(conn.execute(_SELECT_TARGETS, (rule["id"],)))
        ]
    return total, rules


def create_rule(
    conn: Executor,
    *,
    product_spec_id: str,
    version: int | None,
    condition_version: str,
    condition: Any,
    targets: Sequence[Doc],
) -> Doc:
    """Insert a draft rule ``max+1`` for the product spec version (+ targets)."""
    if version is None:
        max_rows = _rows(conn.execute(_SELECT_RULE_MAX_VERSION, (product_spec_id,)))
        version = (int(max_rows[0][0]) if max_rows else 0) + 1
    rule_id = str(uuid.uuid4())
    try:
        conn.execute(
            _INSERT_RULE,
            (
                rule_id,
                product_spec_id,
                version,
                condition_version,
                json.dumps(condition),
            ),
        )
    except psycopg.errors.UniqueViolation as exc:
        raise _already_processed(
            f"Rule version {version} already exists for product specification "
            f"{product_spec_id}"
        ) from exc
    _insert_targets(conn, rule_id, targets)
    return load_rule(conn, rule_id) or {}


def update_rule_content(
    conn: Executor,
    rule_id: str,
    *,
    condition: Any | None,
    targets: Sequence[Doc] | None,
) -> None:
    """Edit a **draft** rule (0 rows → 409); replaces targets wholesale."""
    if condition is not None:
        updated = _rowcount(
            conn.execute(_UPDATE_RULE_CONTENT, (json.dumps(condition), rule_id))
        )
    else:
        updated = _rowcount(conn.execute(_TOUCH_RULE, (rule_id,)))
    if updated != 1:
        raise _state_conflict("Only draft rules can be edited")
    if targets is not None:
        conn.execute(_DELETE_TARGETS, (rule_id,))
        _insert_targets(conn, rule_id, targets)


def delete_rule(conn: Executor, rule_id: str) -> None:
    """Delete a **draft** rule and its targets; 404 unknown, 409 otherwise."""
    rule = load_rule(conn, rule_id)
    if rule is None:
        raise TmfApiError(TmfErrorKind.NOT_FOUND)
    if rule["lifecycle_status"] != "draft":
        raise _state_conflict(
            f"Only draft rules can be deleted (current: {rule['lifecycle_status']})"
        )
    conn.execute(_DELETE_TARGETS, (rule_id,))
    conn.execute(_DELETE_RULE, (rule_id,))


def activate_rule(
    conn: Executor, rule_id: str, product_spec_id: str, target_spec_ids: Sequence[str]
) -> str | None:
    """G1+G2 activation. Returns the retired predecessor's id (or ``None``).

    Order (design G1): (1) upsert ``rule_head`` (write), (2) guard-write every
    target spec asserting ``rowcount == len(targets)`` else 400
    ``ReferenceNotActive``, (3) retire the predecessor, (4) set this rule
    ``active``, (5) point the head at it. Events are written by the caller.
    """
    head = _rows(conn.execute(_UPSERT_HEAD, (product_spec_id,)))
    predecessor = str(head[0][0]) if head and head[0][0] is not None else None
    targets = list(dict.fromkeys(target_spec_ids))
    if targets:
        guarded = _rowcount(conn.execute(_GUARD_TARGET_SPECS, (targets,)))
        if guarded != len(targets):
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="ReferenceNotActive",
                message="A target service specification is no longer active",
            )
    if predecessor is not None and predecessor != rule_id:
        if (
            _rowcount(conn.execute(_SET_RULE_STATE, ("retired", predecessor, "active")))
            != 1
        ):
            predecessor = None  # head was stale; nothing to retire
    elif predecessor == rule_id:
        raise _state_conflict("Rule is already active")
    if _rowcount(conn.execute(_SET_RULE_STATE, ("active", rule_id, "draft"))) != 1:
        raise _state_conflict("Only draft rules can be activated")
    conn.execute(_SET_HEAD, (rule_id, product_spec_id))
    return predecessor


def retire_rule(conn: Executor, rule_id: str, product_spec_id: str) -> None:
    """G1 retirement: write the head first, retire the rule, clear the pointer."""
    conn.execute(_UPSERT_HEAD, (product_spec_id,))
    if _rowcount(conn.execute(_SET_RULE_STATE, ("retired", rule_id, "active"))) != 1:
        raise _state_conflict("Only active rules can be retired")
    conn.execute(_SET_HEAD, (None, product_spec_id))


def find_active_rule(conn: Executor, product_spec_id: str) -> Doc | None:
    """The active rule (with targets) for a product spec version, or ``None``."""
    rows = _rows(conn.execute(_ACTIVE_RULE_FOR, (product_spec_id,)))
    return load_rule(conn, str(rows[0][0])) if rows else None


def rule_referrer_of_spec(
    conn: Executor, spec_id: str, *, states: Sequence[str]
) -> Doc | None:
    """First rule (in ``states``) with a target on this spec version, or ``None``."""
    rows = _rows(conn.execute(_RULE_REFERRER, (spec_id, list(states))))
    if not rows:
        return None
    r = rows[0]
    return {
        "id": str(r[0]),
        "lifecycle_status": str(r[1]),
        "product_spec_id": str(r[2]),
        "version_number": int(r[3]),
    }


# --------------------------------------------------------------------------
# Outbox publish marking
# --------------------------------------------------------------------------

_MARK_OUTBOX_PUBLISHED = (
    "UPDATE service_catalog_outbox SET published_at = now() "
    "WHERE id = %s AND published_at IS NULL"
)


def mark_outbox_published(conn: Executor, row_id: str) -> None:
    """Conditional ``published_at`` update (publisher/sweeper races are no-ops)."""
    conn.execute(_MARK_OUTBOX_PUBLISHED, (row_id,))
