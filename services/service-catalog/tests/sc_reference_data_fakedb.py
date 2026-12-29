"""In-memory DSQL fake for the service-catalog reference-data tests (test-only).

Understands exactly the SQL vocabulary :mod:`service_catalog.reference_data`
issues (SELECT by id / by (type, code) / COUNT / page, INSERT, the guarded
retirement UPDATE, the content UPDATE, the outbox INSERT and the conditional
publish marking) so the handler tests run with real read-your-write semantics
and no AWS. Rows are stored as dicts and projected to positional tuples in the
SELECT's column order (the module maps rows positionally, as psycopg does).

This is a test helper, not shipped surface.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from types import TracebackType
from typing import Any

import psycopg

__all__ = ["ReferenceDSQL", "ReferenceProvider"]

_ENTRY_COLUMNS = (
    "id, type, code, name, description, status, attributes, "
    "created_by, created_at, updated_at"
)

_SELECT_BY_ID_RE = re.compile(
    r"SELECT\s+.+\s+FROM\s+service_catalog_reference_data\s+WHERE\s+id\s*=\s*%s\s*$",
    re.IGNORECASE | re.DOTALL,
)
_SELECT_BY_TYPE_CODE_RE = re.compile(
    r"SELECT\s+.+\s+FROM\s+service_catalog_reference_data\s+"
    r"WHERE\s+type\s*=\s*%s\s+AND\s+code\s*=\s*%s\s*$",
    re.IGNORECASE | re.DOTALL,
)
_COUNT_RE = re.compile(
    r"SELECT\s+COUNT\(\*\)\s+FROM\s+service_catalog_reference_data"
    r"(?:\s+WHERE\s+(?P<where>.+?))?\s*$",
    re.IGNORECASE | re.DOTALL,
)
_SELECT_PAGE_RE = re.compile(
    r"SELECT\s+(?P<cols>.+?)\s+FROM\s+service_catalog_reference_data"
    r"(?:\s+WHERE\s+(?P<where>.+?))?"
    r"\s+ORDER\s+BY\s+(?P<order>\w+(?:\s+(?:ASC|DESC))?"
    r"(?:\s*,\s*\w+(?:\s+(?:ASC|DESC))?)*)"
    r"\s+LIMIT\s+%s\s+OFFSET\s+%s\s*$",
    re.IGNORECASE | re.DOTALL,
)
_INSERT_ENTRY_RE = re.compile(
    r"INSERT\s+INTO\s+service_catalog_reference_data\s*\((?P<cols>[^)]*)\)\s*"
    r"VALUES\s*\((?P<ph>[^)]*)\)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_RETIRE_RE = re.compile(
    r"UPDATE\s+service_catalog_reference_data\s+"
    r"SET\s+status\s*=\s*'retired',\s*updated_at\s*=\s*now\(\)\s+"
    r"WHERE\s+id\s*=\s*%s\s+AND\s+status\s*=\s*'active'\s*$",
    re.IGNORECASE | re.DOTALL,
)
_UPDATE_CONTENT_RE = re.compile(
    r"UPDATE\s+service_catalog_reference_data\s+"
    r"SET\s+name\s*=\s*%s,\s*description\s*=\s*%s,\s*attributes\s*=\s*%s,\s*"
    r"updated_at\s*=\s*now\(\)\s+WHERE\s+id\s*=\s*%s\s*$",
    re.IGNORECASE | re.DOTALL,
)
_INSERT_OUTBOX_RE = re.compile(
    r"INSERT\s+INTO\s+service_catalog_outbox\s*\([^)]*\)\s*VALUES\s*\([^)]*\)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_MARK_PUBLISHED_RE = re.compile(
    r"UPDATE\s+service_catalog_outbox\s+SET\s+published_at\s*=\s*now\(\)\s+"
    r"WHERE\s+id\s*=\s*%s\s+AND\s+published_at\s+IS\s+NULL\s*$",
    re.IGNORECASE | re.DOTALL,
)


def _sort_key(value: Any) -> tuple[int, object]:
    """Timestamps (ISO strings) sort as datetimes; everything else as text."""
    if isinstance(value, str):
        try:
            return (1, datetime.fromisoformat(value).timestamp())
        except ValueError:
            return (0, value)
    return (0, str(value))


def _parse_order_spec(spec: str) -> list[tuple[str, bool]]:
    """``created_at, id`` / ``recorded_at DESC`` → ``[(col, reverse), ...]``."""
    keys: list[tuple[str, bool]] = []
    for part in spec.split(","):
        tokens = part.split()
        if not tokens:
            continue
        reverse = len(tokens) > 1 and tokens[1].upper() == "DESC"
        keys.append((tokens[0], reverse))
    return keys


class _Result:
    """psycopg-cursor stand-in: ``fetchall()`` and ``rowcount`` are used."""

    def __init__(self, rows: list[tuple[Any, ...]], rowcount: int = 0) -> None:
        self._rows = rows
        self.rowcount = rowcount

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._rows


class ReferenceDSQL:
    """Stateful in-memory DSQL connection for the reference-data vocabulary."""

    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []
        self.outbox: list[dict[str, Any]] = []
        self.audit: list[tuple[Any, ...]] = []
        self.executed: list[tuple[str, tuple[Any, ...] | None]] = []

    # -- transaction context manager -------------------------------------
    def transaction(self) -> _Txn:
        return _Txn()

    # -- execute ----------------------------------------------------------
    def execute(self, sql: str, params: Any = None) -> _Result:
        self.executed.append((sql, tuple(params) if params is not None else None))
        body = sql.strip().rstrip(";")
        params = tuple(params) if params is not None else ()

        if _SELECT_BY_ID_RE.match(body):
            entry_id = params[0]
            rows = [e for e in self.entries if str(e["id"]) == str(entry_id)]
            return _Result([self._project(e) for e in rows])

        if _SELECT_BY_TYPE_CODE_RE.match(body):
            type_, code = params[0], params[1]
            rows = [
                e
                for e in self.entries
                if str(e["type"]) == str(type_) and str(e["code"]) == str(code)
            ]
            return _Result([self._project(e) for e in rows])

        count = _COUNT_RE.match(body)
        if count:
            rows = self.entries
            where = count.group("where")
            if where:
                rows, _ = self._apply_filters(rows, where, params)
            return _Result([(len(rows),)])

        page = _SELECT_PAGE_RE.match(body)
        if page:
            rows = self.entries
            where = page.group("where")
            idx = 0
            if where:
                rows, idx = self._apply_filters(rows, where, params)
            # Stable multi-pass sort, least-significant key first, so a
            # two-column ``ORDER BY created_at, id`` is applied in order.
            ordered = list(rows)
            for col, reverse in reversed(_parse_order_spec(page.group("order"))):
                ordered.sort(
                    key=lambda row, c=col: _sort_key(row.get(c)),
                    reverse=reverse,
                )
            limit, offset = params[idx], params[idx + 1]
            cols = [c.strip() for c in page.group("cols").split(",")]
            projected = [tuple(row.get(c) for c in cols) for row in ordered]
            return _Result(projected[offset : offset + limit])

        insert = _INSERT_ENTRY_RE.match(body)
        if insert:
            cols = [c.strip() for c in insert.group("cols").split(",")]
            row: dict[str, Any] = {}
            for index, col in enumerate(cols):
                value = params[index]
                if col == "attributes" and isinstance(value, str):
                    value = json.loads(value)
                row[col] = value
            # The DDL's UNIQUE (type, code) — SQLSTATE 23505.
            if any(
                str(existing["type"]) == str(row["type"])
                and str(existing["code"]) == str(row["code"])
                for existing in self.entries
            ):
                raise psycopg.errors.UniqueViolation(
                    "duplicate key value violates unique constraint "
                    '"uq_sc_reference_data_type_code"'
                )
            # The DDL defaults the fake does not receive as parameters.
            row.setdefault("created_at", "2026-12-16T00:00:00+00:00")
            row.setdefault("updated_at", "2026-12-16T00:00:00+00:00")
            self.entries.append(row)
            return _Result([])

        if _RETIRE_RE.match(body):
            entry_id = params[0]
            matched = 0
            for entry in self.entries:
                if str(entry["id"]) == str(entry_id) and entry["status"] == "active":
                    entry["status"] = "retired"
                    matched += 1
            return _Result([], rowcount=matched)

        update = _UPDATE_CONTENT_RE.match(body)
        if update:
            name, description, attributes, entry_id = params
            for entry in self.entries:
                if str(entry["id"]) == str(entry_id):
                    entry["name"] = name
                    entry["description"] = description
                    entry["attributes"] = (
                        json.loads(attributes)
                        if isinstance(attributes, str)
                        else attributes
                    )
            return _Result([], rowcount=1)

        if _INSERT_OUTBOX_RE.match(body):
            row_id, aggregate_id, event_type, payload = params
            self.outbox.append(
                {
                    "id": row_id,
                    "aggregate_id": aggregate_id,
                    "event_type": event_type,
                    "payload": json.loads(payload),
                }
            )
            return _Result([])

        if _MARK_PUBLISHED_RE.match(body):
            for row in self.outbox:
                if str(row["id"]) == str(params[0]):
                    row["published_at"] = "marked"
            return _Result([])

        # The policy helper's customer-assignment lookup and deny/503 audit
        # write (py-common ``policy.authorize``) run through the same
        # provider; the fake has no assignments and only records audit rows.
        if "identity_customer_assignment" in body:
            return _Result([])
        if body.lower().startswith("insert into identity_audit_entry"):
            self.audit.append(tuple(params))
            return _Result([])

        raise AssertionError(f"ReferenceDSQL: unrecognised SQL: {sql!r}")

    # -- helpers -----------------------------------------------------------
    def _project(self, entry: dict[str, Any]) -> tuple[Any, ...]:
        return (
            entry["id"],
            entry["type"],
            entry["code"],
            entry["name"],
            entry["description"],
            entry["status"],
            entry["attributes"],
            entry["created_by"],
            entry["created_at"],
            entry["updated_at"],
        )

    def _apply_filters(
        self, rows: list[dict[str, Any]], where: str, params: tuple[Any, ...]
    ) -> tuple[list[dict[str, Any]], int]:
        """The fixed ``type = %s AND status = %s`` condition pair."""
        idx = 0
        for condition in re.split(r"\s+AND\s+", where, flags=re.IGNORECASE):
            match = re.match(r"(\w+)\s*=\s*%s\s*$", condition.strip())
            assert match, f"ReferenceDSQL: unsupported WHERE {condition!r}"
            col = match.group(1)
            value = params[idx]
            idx += 1
            rows = [row for row in rows if str(row.get(col)) == str(value)]
        return rows, idx


class _Txn:
    def __enter__(self) -> None:
        return None

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None


class ReferenceProvider:
    """ConnectionProvider returning one fixed :class:`ReferenceDSQL`."""

    def __init__(self, conn: ReferenceDSQL) -> None:
        self.conn = conn

    def connect(self) -> ReferenceDSQL:
        return self.conn

    def invalidate(self, conn: Any) -> None:
        pass
