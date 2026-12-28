"""Parameterized SQL work functions and the OCC unit of work (design › Data model).

Every statement is composed through the validated helpers
(:func:`galaxy_common.db.select_from` / :func:`galaxy_common.db.count_from`) or
is a fixed literal; values are only ever ``%s``-bound parameters (AGENTS.md
§8.4). Optional collection filters use fixed condition literals joined with
``AND`` in a fixed order inside the composers, so the SQL shape is deterministic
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
    count_from,
    select_from,
)
from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = [
    "DRY_RUN_RETENTION",
    "OCC_RETRY",
    "Repository",
    "UnitListener",
    "activate_rule",
    "attach_pattern",
    "copy_rule",
    "copy_specification",
    "create_pattern",
    "create_rule",
    "create_spec",
    "delete_pattern",
    "delete_rule",
    "delete_spec",
    "detach_pattern",
    "find_active_rule",
    "find_active_rule_in_environment",
    "find_active_spec_in_environment",
    "has_dry_run",
    "is_spec_guarded_by_active_rule",
    "list_audit_records",
    "list_patterns",
    "list_rules",
    "list_specs",
    "load_audit_record",
    "load_characteristics",
    "load_pattern",
    "load_rule",
    "load_rule_environment",
    "load_spec",
    "load_spec_environment",
    "load_spec_summary",
    "pattern_referrer",
    "query_expired_batch",
    "reactivate_rule_version",
    "reactivate_spec_version",
    "record_dry_run",
    "replace_characteristics",
    "retire_rule",
    "retire_rule_version",
    "retire_spec_version",
    "rule_referrer_of_spec",
    "set_pattern_lifecycle",
    "set_rule_head",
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
) -> tuple[tuple[str, ...], tuple[Any, ...]]:
    """Present fixed condition fragments (in order) and their bound params."""
    present = [key for key in order if values.get(key) is not None]
    return tuple(conditions[key] for key in present), tuple(
        values[key] for key in present
    )


# --------------------------------------------------------------------------
# Audit records (add-catalog-effective-dates-and-promotion task 5.2 — read-only;
# the write path is the shared AuditWriter in service_catalog.audit, and the
# router refuses every write method with a 405, so no DML path exists here)
# --------------------------------------------------------------------------

_AUDIT_COLUMNS: tuple[str, ...] = (
    "id",
    "entity_type",
    "entity_id",
    "action",
    "actor_id",
    "actor_type",
    "environment",
    "correlation_id",
    "old_values",
    "new_values",
    "context",
    "recorded_at",
)
_AUDIT_SELECT_BY_ID = select_from(
    _AUDIT_COLUMNS, "service_catalog_audit_record", where=("id = %s",)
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


# --------------------------------------------------------------------------
# Service specifications (+ characteristics)
# --------------------------------------------------------------------------

_SPEC_COLUMNS: tuple[str, ...] = (
    "id",
    "family_key",
    "family_name",
    "version_number",
    "name",
    "description",
    "service_role",
    "lifecycle_status",
    "fulfillment_pattern_id",
    "row_version",
    "created_at",
    "updated_at",
    "environment",
    "valid_from",
    "valid_to",
)
_SELECT_SPEC = select_from(_SPEC_COLUMNS, "service_catalog_spec", where=("id = %s",))
#: Version numbering is per ``(family_key, environment)`` (D2/ADR-0026 §1).
_SELECT_SPEC_MAX_VERSION = (
    "SELECT COALESCE(MAX(version_number), 0) FROM service_catalog_spec "
    "WHERE family_key = %s AND environment = %s"
)
_INSERT_SPEC = (
    "INSERT INTO service_catalog_spec (id, family_key, family_name, version_number, "
    "name, description, service_role, lifecycle_status, environment, valid_from, "
    "valid_to) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, 'draft', %s, %s, %s)"
)
_SPEC_COUNT = count_from("service_catalog_spec")
_SPEC_LIST = select_from(_SPEC_COLUMNS, "service_catalog_spec")
_SPEC_CONDITIONS = {
    "lifecycle_status": "lifecycle_status = %s",
    "service_role": "service_role = %s",
    "family_key": "family_key = %s",
    "name": "name = %s",
    "environment": "environment = %s",
}
_SPEC_CONDITION_ORDER = (
    "lifecycle_status",
    "service_role",
    "family_key",
    "name",
    "environment",
)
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

#: The activation gate (design D6): returns the row only when ``valid_from`` is
#: in the future per the DATABASE clock (single clock). 0 rows = gate open.
_SELECT_VALID_FROM_FUTURE = (
    "SELECT valid_from FROM service_catalog_spec "
    "WHERE id = %s AND valid_from IS NOT NULL AND valid_from > now()"
)
#: The approval-time source re-check (TM-04): returns the row only when the
#: source's ``valid_to`` has passed per the DATABASE clock. 0 rows = not expired.
_SELECT_VALID_TO_PASSED = (
    "SELECT valid_to FROM service_catalog_spec "
    "WHERE id = %s AND valid_to IS NOT NULL AND valid_to <= now()"
)
_UPDATE_SPEC_EFFECTIVE_DATES = (
    "UPDATE service_catalog_spec SET valid_from = %s, valid_to = %s, "
    "row_version = row_version + 1, updated_at = now() WHERE id = %s"
)
#: The read-only pre-read of the stored version's environment (the Cedar
#: context source for patch/delete).
_SELECT_SPEC_ENVIRONMENT = "SELECT environment FROM service_catalog_spec WHERE id = %s"

_CHAR_COLUMNS: tuple[str, ...] = (
    "name",
    "value_type",
    "required",
    "min_value",
    "max_value",
    "allowed_values",
)
_SELECT_CHARS = select_from(
    _CHAR_COLUMNS,
    "service_catalog_characteristic",
    where=("spec_id = %s",),
    order_by=("position",),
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
        # environment defaults dev (the DDL DEFAULT backfills every row; a
        # seeded fake row without the column reads as dev). Effective dates stay
        # raw (datetime | None) so the gate/window checks compare directly.
        "environment": _opt_str(row[12]) or "dev",
        "valid_from": row[13],
        "valid_to": row[14],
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
    environment: str | None = None,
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
            "environment": environment,
        },
    )
    total_rows = _rows(
        conn.execute(count_from("service_catalog_spec", where=where), params)
    )
    total = int(total_rows[0][0]) if total_rows else 0
    rows = _rows(
        conn.execute(
            select_from(
                _SPEC_COLUMNS,
                "service_catalog_spec",
                where=where,
                order_by=("created_at", "id"),
                limit_offset=True,
            ),
            (*params, limit, offset),
        )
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
    environment: str = "dev",
    valid_from: datetime | None = None,
    valid_to: datetime | None = None,
) -> Doc:
    """Insert a new draft version. ``version`` defaults to ``max+1`` computed in
    this transaction for the ``(family_key, environment)`` pair (D2); a unique
    violation → 409 ``AlreadyProcessed``. ``environment`` defaults ``dev``
    (direct authoring is dev-only; the Cedar forbid rejects test/prod).
    ``valid_from``/``valid_to`` are the effective dates (nullable = unbounded;
    the window is validated at the boundary)."""
    if version is None:
        max_rows = _rows(
            conn.execute(_SELECT_SPEC_MAX_VERSION, (family_key, environment))
        )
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
                environment,
                valid_from,
                valid_to,
            ),
        )
    except psycopg.errors.UniqueViolation as exc:
        raise _already_processed(
            f"Version {version} already exists for family '{family_key}' "
            f"in environment '{environment}'"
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


def check_activation_gate(conn: Executor, spec_id: str) -> datetime | None:
    """The ``test → active`` activation gate (design D6).

    Returns ``valid_from`` when the gate **blocks** — ``now() < valid_from`` per
    the database clock (single clock) — else ``None``. The comparison runs in
    SQL (``valid_from > now()``), so the database is the only clock. The caller
    raises a 409 ``NotYetEffective`` naming the returned date; state is unchanged
    and no event is written (the caller never reaches the transition step)."""
    rows = _rows(conn.execute(_SELECT_VALID_FROM_FUTURE, (spec_id,)))
    return rows[0][0] if rows else None


def check_source_expired(conn: Executor, spec_id: str) -> datetime | None:
    """The approval-time ``valid_to`` re-check (TM-04): returns ``valid_to``
    when the source's window has closed per the database clock
    (``now() >= valid_to``), else None. The caller raises a 409
    ``SourceExpired`` naming the returned date."""
    rows = _rows(conn.execute(_SELECT_VALID_TO_PASSED, (spec_id,)))
    return rows[0][0] if rows else None


def update_spec_effective_dates(
    conn: Executor,
    spec_id: str,
    valid_from: datetime | None,
    valid_to: datetime | None,
) -> None:
    """Set the effective dates (caller validated the state + the window).

    Editable only while the version is ``draft``/``test`` (the handler rejects a
    change on ``active``/``retired`` with a 409 before reaching here)."""
    conn.execute(_UPDATE_SPEC_EFFECTIVE_DATES, (valid_from, valid_to, spec_id))


def load_spec_environment(conn: Executor, spec_id: str) -> str:
    """Read-only pre-read of the stored version's environment (Cedar context).

    An **unknown id returns ``"dev"``** so ``authorize`` passes and the
    transactional load returns 404 — the delivered validation order is
    preserved (the pre-read never reveals existence). Side-effect-free."""
    rows = _rows(conn.execute(_SELECT_SPEC_ENVIRONMENT, (spec_id,)))
    if not rows or rows[0][0] is None:
        return "dev"
    return str(rows[0][0])


# --------------------------------------------------------------------------
# Fulfillment patterns and dry runs
# --------------------------------------------------------------------------

_PATTERN_COLUMNS: tuple[str, ...] = (
    "id",
    "spec_id",
    "version_number",
    "name",
    "description",
    "lifecycle_status",
    "dsl_version",
    "step_count",
    "content",
    "content_sha256",
    "row_version",
    "created_at",
    "updated_at",
)
_SELECT_PATTERN = select_from(
    _PATTERN_COLUMNS, "service_catalog_pattern", where=("id = %s",)
)
_PATTERN_COUNT = count_from("service_catalog_pattern")
_PATTERN_LIST = select_from(_PATTERN_COLUMNS, "service_catalog_pattern")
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
    total_rows = _rows(
        conn.execute(count_from("service_catalog_pattern", where=where), params)
    )
    total = int(total_rows[0][0]) if total_rows else 0
    rows = _rows(
        conn.execute(
            select_from(
                _PATTERN_COLUMNS,
                "service_catalog_pattern",
                where=where,
                order_by=("created_at", "id"),
                limit_offset=True,
            ),
            (*params, limit, offset),
        )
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

_RULE_COLUMNS: tuple[str, ...] = (
    "id",
    "product_spec_id",
    "version_number",
    "lifecycle_status",
    "condition_version",
    "condition",
    "row_version",
    "created_at",
    "updated_at",
    "environment",
)
_SELECT_RULE = select_from(_RULE_COLUMNS, "service_catalog_rule", where=("id = %s",))
#: The read-only pre-read of the stored rule version's environment (the Cedar
#: context for patch/delete — TM-01; mirrors ``_SELECT_SPEC_ENVIRONMENT``).
_SELECT_RULE_ENVIRONMENT = "SELECT environment FROM service_catalog_rule WHERE id = %s"
_RULE_COUNT = count_from("service_catalog_rule")
_RULE_LIST = select_from(_RULE_COLUMNS, "service_catalog_rule")
_RULE_CONDITIONS = {
    "product_spec_id": "product_spec_id = %s",
    "lifecycle_status": "lifecycle_status = %s",
    "environment": "environment = %s",
}
_RULE_CONDITION_ORDER = ("product_spec_id", "lifecycle_status", "environment")
#: Rule version numbering is per ``(product_spec_id, environment)`` (D2).
_SELECT_RULE_MAX_VERSION = (
    "SELECT COALESCE(MAX(version_number), 0) FROM service_catalog_rule "
    "WHERE product_spec_id = %s AND environment = %s"
)
_INSERT_RULE = (
    "INSERT INTO service_catalog_rule (id, product_spec_id, version_number, "
    "lifecycle_status, condition_version, condition, environment) "
    "VALUES (%s, %s, %s, 'draft', %s, %s::jsonb, %s)"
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

_TARGET_COLUMNS: tuple[str, ...] = (
    "spec_id",
    "service_role",
    "multiplicity",
    "mappings",
    "product_link_check",
)
_SELECT_TARGETS = select_from(
    _TARGET_COLUMNS,
    "service_catalog_rule_target",
    where=("rule_id = %s",),
    order_by=("position",),
)
_INSERT_TARGET = (
    "INSERT INTO service_catalog_rule_target (id, rule_id, position, spec_id, "
    "service_role, multiplicity, mappings, product_link_check) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s)"
)
_DELETE_TARGETS = "DELETE FROM service_catalog_rule_target WHERE rule_id = %s"

# G1 (design): first-ever concurrent inserts conflict on the PK; later ones on the row.
# The head is keyed ``(product_spec_id, environment)`` (ADR-0026 §6): one guard row
# per product-spec-version AND environment.
_UPSERT_HEAD = (
    "INSERT INTO service_catalog_rule_head "
    "(product_spec_id, environment, active_rule_id, row_version) "
    "VALUES (%s, %s, NULL, 0) ON CONFLICT (product_spec_id, environment) DO UPDATE SET "
    "row_version = service_catalog_rule_head.row_version + 1, updated_at = now() "
    "RETURNING active_rule_id"
)
_SET_HEAD = (
    "UPDATE service_catalog_rule_head SET active_rule_id = %s, updated_at = now() "
    "WHERE product_spec_id = %s AND environment = %s"
)
# G2 (design): every target must still be active and its row is written.
_GUARD_TARGET_SPECS = (
    "UPDATE service_catalog_spec SET row_version = row_version + 1, updated_at = now() "
    "WHERE id = ANY(%s::uuid[]) AND lifecycle_status = 'active'"
)
#: The decomposition-head resolution (design › Handlers): the highest-environment
#: active rule for a product spec version (prod > test > dev), highest version as
#: the tiebreak. Preserves the delivered dev-only behaviour bit-for-bit until the
#: first promotion (a dev-only dataset resolves identically before and after).
_ACTIVE_RULE_FOR = (
    "SELECT id FROM service_catalog_rule "
    "WHERE product_spec_id = %s AND lifecycle_status = 'active' "
    "ORDER BY CASE environment WHEN 'prod' THEN 3 WHEN 'test' THEN 2 ELSE 1 END DESC, "
    "version_number DESC LIMIT 1"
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
        # environment defaults dev (the DDL DEFAULT backfills every row).
        "environment": _opt_str(row[9]) or "dev",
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


def load_rule_environment(conn: Executor, rule_id: str) -> str:
    """Read-only pre-read of the stored rule version's environment (Cedar context).

    An **unknown id returns ``"dev"``** so ``authorize`` passes and the
    transactional load returns 404 — the delivered validation order is
    preserved (the pre-read never reveals existence). Side-effect-free.
    Mirrors :func:`load_spec_environment` (product-catalog pattern)."""
    rows = _rows(conn.execute(_SELECT_RULE_ENVIRONMENT, (rule_id,)))
    if not rows or rows[0][0] is None:
        return "dev"
    return str(rows[0][0])


def list_rules(
    conn: Executor,
    *,
    product_spec_id: str | None = None,
    lifecycle_status: str | None = None,
    environment: str | None = None,
    offset: int,
    limit: int,
) -> tuple[int, list[Doc]]:
    where, params = _where(
        _RULE_CONDITIONS,
        _RULE_CONDITION_ORDER,
        {
            "product_spec_id": product_spec_id,
            "lifecycle_status": lifecycle_status,
            "environment": environment,
        },
    )
    total_rows = _rows(
        conn.execute(count_from("service_catalog_rule", where=where), params)
    )
    total = int(total_rows[0][0]) if total_rows else 0
    rows = _rows(
        conn.execute(
            select_from(
                _RULE_COLUMNS,
                "service_catalog_rule",
                where=where,
                order_by=("created_at", "id"),
                limit_offset=True,
            ),
            (*params, limit, offset),
        )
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
    environment: str = "dev",
) -> Doc:
    """Insert a draft rule ``max+1`` for the product spec version (+ targets).

    Version numbering is per ``(product_spec_id, environment)`` (D2).
    ``environment`` defaults ``dev`` (direct authoring is dev-only; the Cedar
    forbid rejects test/prod). Rules carry **no effective dates** — they inherit
    effective behavior through promotion."""
    if version is None:
        max_rows = _rows(
            conn.execute(_SELECT_RULE_MAX_VERSION, (product_spec_id, environment))
        )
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
                environment,
            ),
        )
    except psycopg.errors.UniqueViolation as exc:
        raise _already_processed(
            f"Rule version {version} already exists for product specification "
            f"{product_spec_id} in environment '{environment}'"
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
    conn: Executor,
    rule_id: str,
    product_spec_id: str,
    target_spec_ids: Sequence[str],
    environment: str = "dev",
) -> str | None:
    """G1+G2 activation. Returns the retired predecessor's id (or ``None``).

    Order (design G1): (1) upsert ``rule_head[(product_spec_id, environment)]``
    (write), (2) guard-write every target spec asserting ``rowcount == len(targets)``
    else 400 ``ReferenceNotActive``, (3) retire the predecessor, (4) set this rule
    ``active``, (5) point the head at it. Events are written by the caller.
    """
    head = _rows(conn.execute(_UPSERT_HEAD, (product_spec_id, environment)))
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
    conn.execute(_SET_HEAD, (rule_id, product_spec_id, environment))
    return predecessor


def retire_rule(
    conn: Executor, rule_id: str, product_spec_id: str, environment: str = "dev"
) -> None:
    """G1 retirement: write the head first, retire the rule, clear the pointer."""
    conn.execute(_UPSERT_HEAD, (product_spec_id, environment))
    if _rowcount(conn.execute(_SET_RULE_STATE, ("retired", rule_id, "active"))) != 1:
        raise _state_conflict("Only active rules can be retired")
    conn.execute(_SET_HEAD, (None, product_spec_id, environment))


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
# Audit-record reads (task 5.2 — auth-only; newest first by ``recordedAt``)
# --------------------------------------------------------------------------


def _audit_row_to_record(row: Row) -> Doc:
    """Map a ``service_catalog_audit_record`` row to its resource attributes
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
) -> tuple[int, list[Doc]]:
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
    count_rows = _rows(
        conn.execute(
            count_from("service_catalog_audit_record", where=conditions), params
        )
    )
    total = int(count_rows[0][0]) if count_rows else 0
    rows = _rows(
        conn.execute(
            select_from(
                _AUDIT_COLUMNS,
                "service_catalog_audit_record",
                where=conditions,
                order_by=("recorded_at DESC",),
                limit_offset=True,
            ),
            params + (limit, offset),
        )
    )
    return total, [_audit_row_to_record(row) for row in rows]


def load_audit_record(conn: Executor, record_id: str) -> Doc | None:
    """Load one audit record, or None."""
    rows = _rows(conn.execute(_AUDIT_SELECT_BY_ID, (record_id,)))
    return _audit_row_to_record(rows[0]) if rows else None


# --------------------------------------------------------------------------
# Promotion apply / rollback / expiry-sweep primitives
# (add-catalog-effective-dates-and-promotion tasks 7.2/7.3/8.2, design ›
# Workflows A/B/C). Every statement is a fixed literal with ``%s`` placeholders;
# values are only ever parameters (AGENTS.md §8.4).
# --------------------------------------------------------------------------

# -- Service specifications --------------------------------------------------

#: The full source row INCLUDING ``family_key`` (the copy needs it; the public
#: ``_spec_from_row`` keeps it too, but this projection is the copy's contract).
_SELECT_SPEC_FOR_COPY = (
    "SELECT id, family_key, family_name, version_number, name, description, "
    "service_role, lifecycle_status, fulfillment_pattern_id, environment, "
    "valid_from, valid_to FROM service_catalog_spec WHERE id = %s"
)
#: The active predecessor in a target environment (the rollback point), newest
#: version first; 0 rows = the family's first promotion in that environment.
_SELECT_ACTIVE_SPEC_IN_ENV = (
    "SELECT id FROM service_catalog_spec "
    "WHERE family_key = %s AND environment = %s AND lifecycle_status = 'active' "
    "ORDER BY version_number DESC LIMIT %s"
)
#: The promotion copy lands ``active`` directly and carries the source's
#: ``fulfillment_pattern_id`` pointer verbatim (pattern content is global;
#: pattern promotion is deferred — HLD Risks).
_INSERT_SPEC_COPY = (
    "INSERT INTO service_catalog_spec (id, family_key, family_name, "
    "version_number, name, description, service_role, lifecycle_status, "
    "fulfillment_pattern_id, environment, valid_from, valid_to) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, 'active', %s, %s, %s, %s)"
)
#: State-guarded conditional swaps (TM-03): a 0-row match means the guard did
#: not hold — the caller maps it to a 409 StateConflict with nothing changed.
_RETIRE_SPEC_CONDITIONAL = (
    "UPDATE service_catalog_spec SET lifecycle_status = 'retired', "
    "row_version = row_version + 1, updated_at = now() "
    "WHERE id = %s AND lifecycle_status = 'active'"
)
_REACTIVATE_SPEC_CONDITIONAL = (
    "UPDATE service_catalog_spec SET lifecycle_status = 'active', "
    "row_version = row_version + 1, updated_at = now() "
    "WHERE id = %s AND lifecycle_status = 'retired'"
)
#: The characteristics of a spec version in declared order (the copy reads them).
_SELECT_CHARS_FOR_COPY = (
    "SELECT name, value_type, required, min_value, max_value, allowed_values "
    "FROM service_catalog_characteristic WHERE spec_id = %s ORDER BY position"
)


def load_spec_summary(conn: Executor, spec_id: str) -> Doc | None:
    """Load a spec version's key fields **including ``family_key``** (the
    promotion source check needs the internal slug). Returns None when the
    version does not exist. Characteristics are not loaded."""
    return load_spec(conn, spec_id, with_characteristics=False)


def find_active_spec_in_environment(
    conn: Executor, family_key: str, environment: str
) -> str | None:
    """The id of the family's ``active`` version in ``environment`` (the
    promotion's predecessor / rollback point), newest version first; None when
    the family has no active version there (its first promotion)."""
    rows = _rows(conn.execute(_SELECT_ACTIVE_SPEC_IN_ENV, (family_key, environment, 1)))
    return str(rows[0][0]) if rows else None


def retire_spec_version(conn: Executor, spec_id: str) -> int:
    """State-guarded ``active → retired`` swap; returns the rows changed (0 =
    the guard did not hold — the caller maps it to a 409, nothing changed)."""
    return _rowcount(conn.execute(_RETIRE_SPEC_CONDITIONAL, (spec_id,)))


def reactivate_spec_version(conn: Executor, spec_id: str) -> int:
    """State-guarded ``retired → active`` swap (the rollback point's internal
    re-activation — never a client lifecycle PATCH); returns the rows changed
    (0 = the guard did not hold — the caller maps it to a 409)."""
    return _rowcount(conn.execute(_REACTIVATE_SPEC_CONDITIONAL, (spec_id,)))


def copy_specification(
    conn: Executor, source_spec_id: str, target_environment: str
) -> Doc | None:
    """Copy a source spec version + its characteristic rows into
    ``target_environment`` as a new version of the same family, immediately
    ``active`` (design › Workflows B). Returns the new version's dict (with
    characteristics), or None when the source does not exist.

    The version number continues the target environment's numbering
    (``max(version_number)+1`` for ``(family_key, target_environment)`` — D2).
    The ``fulfillment_pattern_id`` pointer and the effective dates are copied
    verbatim (the content approved at promotion is exactly the content at
    creation time). The source is **not** touched.
    """
    source_rows = _rows(conn.execute(_SELECT_SPEC_FOR_COPY, (source_spec_id,)))
    if not source_rows:
        return None
    row = source_rows[0]
    family_key = str(row[1])
    max_rows = _rows(
        conn.execute(_SELECT_SPEC_MAX_VERSION, (family_key, target_environment))
    )
    version = (int(max_rows[0][0]) if max_rows else 0) + 1

    new_id = str(uuid.uuid4())
    conn.execute(
        _INSERT_SPEC_COPY,
        (
            new_id,
            family_key,
            str(row[2]),  # family_name
            version,
            str(row[4]),  # name
            row[5],  # description
            str(row[6]),  # service_role
            _opt_str(row[8]),  # fulfillment_pattern_id (copied verbatim)
            target_environment,
            # _SELECT_SPEC_FOR_COPY column order: … service_role(6),
            # lifecycle_status(7), fulfillment_pattern_id(8), environment(9),
            # valid_from(10), valid_to(11) — lifecycle_status is skipped (the
            # copy lands 'active' via the statement literal), so the effective
            # dates are rows 10/11 (NOT 9/10: row 9 is ``environment``).
            row[10],  # valid_from (copied verbatim)
            row[11],  # valid_to (copied verbatim)
        ),
    )
    # Copy the characteristic rows with new ids (payloads verbatim, declared
    # order preserved — ``position`` is re-derived 0..n from the source order).
    for position, char_rows in enumerate(
        _rows(conn.execute(_SELECT_CHARS_FOR_COPY, (source_spec_id,)))
    ):
        allowed = char_rows[5]
        conn.execute(
            _INSERT_CHAR,
            (
                str(uuid.uuid4()),
                new_id,
                position,
                str(char_rows[0]),
                str(char_rows[1]),
                bool(char_rows[2]),
                char_rows[3],
                char_rows[4],
                None if allowed is None else json.dumps(allowed),
            ),
        )
    return load_spec(conn, new_id)


# -- Decomposition rules -----------------------------------------------------

#: The full source rule row (the copy needs condition + condition_version).
_SELECT_RULE_FOR_COPY = (
    "SELECT id, product_spec_id, version_number, lifecycle_status, "
    "condition_version, condition, environment FROM service_catalog_rule "
    "WHERE id = %s"
)
#: The active predecessor rule in a target environment (the rollback point),
#: newest version first; 0 rows = the first promotion in that environment.
_SELECT_ACTIVE_RULE_IN_ENV = (
    "SELECT id FROM service_catalog_rule "
    "WHERE product_spec_id = %s AND environment = %s "
    "AND lifecycle_status = 'active' ORDER BY version_number DESC LIMIT %s"
)
_INSERT_RULE_COPY = (
    "INSERT INTO service_catalog_rule (id, product_spec_id, version_number, "
    "lifecycle_status, condition_version, condition, environment) "
    "VALUES (%s, %s, %s, 'active', %s, %s::jsonb, %s)"
)
_RETIRE_RULE_CONDITIONAL = (
    "UPDATE service_catalog_rule SET lifecycle_status = 'retired', "
    "row_version = row_version + 1, updated_at = now() "
    "WHERE id = %s AND lifecycle_status = 'active'"
)
_REACTIVATE_RULE_CONDITIONAL = (
    "UPDATE service_catalog_rule SET lifecycle_status = 'active', "
    "row_version = row_version + 1, updated_at = now() "
    "WHERE id = %s AND lifecycle_status = 'retired'"
)
#: The rule targets of a rule in declared (evaluation) order (the copy reads them).
_SELECT_TARGETS_FOR_COPY = (
    "SELECT position, spec_id, service_role, multiplicity, mappings, "
    "product_link_check FROM service_catalog_rule_target "
    "WHERE rule_id = %s ORDER BY position"
)
#: The head upsert that points the target environment's head at the applied
#: rule (delivered G1 technique, keyed ``(product_spec_id, environment)``).
_UPSERT_HEAD_SET = (
    "INSERT INTO service_catalog_rule_head "
    "(product_spec_id, environment, active_rule_id, row_version) "
    "VALUES (%s, %s, %s, 1) ON CONFLICT (product_spec_id, environment) "
    "DO UPDATE SET active_rule_id = %s, "
    "row_version = service_catalog_rule_head.row_version + 1, updated_at = now()"
)


def find_active_rule_in_environment(
    conn: Executor, product_spec_id: str, environment: str
) -> str | None:
    """The id of the ``active`` rule for a product spec version in
    ``environment`` (the promotion's predecessor / rollback point), newest
    version first; None when there is none."""
    rows = _rows(
        conn.execute(_SELECT_ACTIVE_RULE_IN_ENV, (product_spec_id, environment, 1))
    )
    return str(rows[0][0]) if rows else None


def retire_rule_version(conn: Executor, rule_id: str) -> int:
    """State-guarded ``active → retired`` swap for a rule; returns the rows
    changed (0 = the guard did not hold — the caller maps it to a 409)."""
    return _rowcount(conn.execute(_RETIRE_RULE_CONDITIONAL, (rule_id,)))


def reactivate_rule_version(conn: Executor, rule_id: str) -> int:
    """State-guarded ``retired → active`` swap for a rule (the rollback point's
    internal re-activation); returns the rows changed (0 = the guard did not
    hold — the caller maps it to a 409)."""
    return _rowcount(conn.execute(_REACTIVATE_RULE_CONDITIONAL, (rule_id,)))


def copy_rule(
    conn: Executor, source_rule_id: str, target_environment: str
) -> Doc | None:
    """Copy a source rule version + its target rows into ``target_environment``
    as a new version, immediately ``active`` (design › Workflows B step 5).

    Returns the new rule's dict (with targets), or None when the source does not
    exist. ``condition``/``condition_version`` and every target field
    (``position``, ``spec_id``, ``service_role``, ``multiplicity``, ``mappings``,
    ``product_link_check``) are copied verbatim — target order preserved. The
    version number continues the target environment's numbering for
    ``(product_spec_id, target_environment)`` (D2). The head is **not** touched
    here (the caller upserts it via :func:`set_rule_head`).
    """
    source_rows = _rows(conn.execute(_SELECT_RULE_FOR_COPY, (source_rule_id,)))
    if not source_rows:
        return None
    row = source_rows[0]
    product_spec_id = str(row[1])
    max_rows = _rows(
        conn.execute(_SELECT_RULE_MAX_VERSION, (product_spec_id, target_environment))
    )
    version = (int(max_rows[0][0]) if max_rows else 0) + 1

    new_id = str(uuid.uuid4())
    conn.execute(
        _INSERT_RULE_COPY,
        (
            new_id,
            product_spec_id,
            version,
            str(row[4]),  # condition_version
            json.dumps(row[5]) if not isinstance(row[5], str) else row[5],
            target_environment,
        ),
    )
    # Copy the target rows with new ids (payloads verbatim, order preserved).
    for position, target in enumerate(
        _rows(conn.execute(_SELECT_TARGETS_FOR_COPY, (source_rule_id,)))
    ):
        conn.execute(
            _INSERT_TARGET,
            (
                str(uuid.uuid4()),
                new_id,
                position,
                str(target[1]),  # spec_id
                str(target[2]),  # service_role
                str(target[3]),  # multiplicity
                json.dumps(target[4]) if not isinstance(target[4], str) else target[4],
                str(target[5]),  # product_link_check
            ),
        )
    return load_rule(conn, new_id)


def set_rule_head(
    conn: Executor, product_spec_id: str, environment: str, rule_id: str
) -> None:
    """Point the ``(product_spec_id, environment)`` head at ``rule_id`` (the
    applied rule), upserting the guard row (delivered G1 technique)."""
    conn.execute(_UPSERT_HEAD_SET, (product_spec_id, environment, rule_id, rule_id))


# -- Expiry sweep (task 8.2) -------------------------------------------------

#: One keyset-paginated batch of the expired ``active`` spec versions (design ›
#: Workflows A step 1). ``cursor`` is the keyset cursor (``id > cursor``; None
#: for the first batch); ``limit`` the batch size. Retirement never alters
#: content — the caller writes no child rows.
_SELECT_EXPIRED_BATCH = (
    "SELECT id, name, version_number, family_name, environment, service_role "
    "FROM service_catalog_spec "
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
    "SELECT id, name, version_number, family_name, environment, service_role "
    "FROM service_catalog_spec "
    "WHERE lifecycle_status = 'active' AND valid_to IS NOT NULL "
    "AND valid_to <= now() "
    "ORDER BY id LIMIT %s"
)
#: The reference-guard (design › Workflows A step 2): a candidate is skipped if
#: an **active** decomposition rule version in the **same environment** targets
#: it (mirrors the delivered retire-while-referenced rule; ADR-0027 §3).
_SELECT_ACTIVE_RULE_GUARD = (
    "SELECT 1 FROM service_catalog_rule r "
    "JOIN service_catalog_rule_target t ON t.rule_id = r.id "
    "WHERE t.spec_id = %s AND r.lifecycle_status = 'active' "
    "AND r.environment = %s LIMIT 1"
)


def query_expired_batch(conn: Executor, cursor: str | None, limit: int) -> list[Doc]:
    """One keyset-paginated batch of the expired ``active`` spec versions.

    ``cursor`` is the keyset cursor (``id > cursor``); **None (or empty) for the
    first batch** — the first page omits the ``id >`` predicate, because an
    empty string is not a valid uuid on real DSQL.

    Returns the candidates with the fields the retire-one transaction needs
    (id, name, version, family_name, environment)."""
    if cursor:
        rows = _rows(conn.execute(_SELECT_EXPIRED_BATCH, (cursor, limit)))
    else:
        rows = _rows(conn.execute(_SELECT_EXPIRED_FIRST_BATCH, (limit,)))
    return [
        {
            "id": str(row[0]),
            "name": str(row[1]),
            "version": int(row[2]),
            "family_name": str(row[3]),
            "environment": _opt_str(row[4]) or "dev",
            "service_role": _opt_str(row[5]) or "CFS",
        }
        for row in rows
    ]


def is_spec_guarded_by_active_rule(
    conn: Executor, spec_id: str, environment: str
) -> bool:
    """True when an **active** decomposition rule version in ``environment``
    targets ``spec_id`` (the sweep reference-guard). The comparison runs in SQL
    (same-environment scoping: a dev rule does not guard a ``test`` spec)."""
    return bool(_rows(conn.execute(_SELECT_ACTIVE_RULE_GUARD, (spec_id, environment))))
