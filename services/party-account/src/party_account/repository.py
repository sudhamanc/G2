"""Parameterized SQL work functions for :func:`galaxy_common.db.transaction`
(design §2/§4 — task 2.2).

Every function takes the transaction's ``Executor`` and runs **inside** the
caller's ``db.transaction`` (bounded OCC retry lives in the library). Rules
honored throughout (AGENTS.md §8.4):

- parameterized SQL only — identifiers are static literals, values are
  parameters (never interpolated);
- the projection upserts are keyed on ``(system_of_record, external_id)`` and
  idempotent: a ``UniqueViolation`` on INSERT (the lost race — two syncs
  upserting the same reference) **propagates to the transaction boundary**,
  where the batch is rolled back and retried — the retry's SELECT finds the
  committed row and takes the UPDATE path (design §2; test-4: real
  DSQL/Postgres aborts the transaction on 23505, so the conversion cannot
  happen inside the aborted transaction);
- the PM row-filter is pushed into SQL on the typed columns
  (``WHERE external_id = ANY(%s)`` / ``WHERE customer_external_id = ANY(%s)``,
  the delivered ICA-09 pattern) — the assigned keys are parameters;
- the outbox publish mark is the conditional
  ``UPDATE … WHERE id = %s AND published_at IS NULL`` (OCC-safe by
  construction — the event-hub sweeper's pattern).

Rows are returned as plain dicts (the handlers map them to TMF resources);
``jsonb`` columns (``attributes``, ``counts``) come back parsed by psycopg.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Any

from galaxy_common.db import Executor, _rows_of

__all__ = [
    "accounts_by_external_id",
    "customers_by_external_id",
    "existing_party_roles",
    "finish_sync_run",
    "get_account_by_id",
    "get_customer_by_id",
    "get_party_role_by_id",
    "insert_interaction",
    "insert_sync_run",
    "list_accounts",
    "list_customers",
    "list_interactions",
    "list_party_roles",
    "list_sync_runs",
    "mark_outbox_published",
    "party_roles_by_external_id",
    "party_roles_by_external_ids",
    "reconcile_stale_sync_runs",
    "upsert_account",
    "upsert_customer",
    "upsert_party_role",
]

# --------------------------------------------------------------------------
# Row mapping helpers
# --------------------------------------------------------------------------


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _row_to_dict(columns: tuple[str, ...], row: tuple[Any, ...]) -> dict[str, Any]:
    return dict(zip(columns, row, strict=True))


_CUSTOMER_COLUMNS = (
    "id",
    "external_id",
    "system_of_record",
    "name",
    "description",
    "status",
    "last_synced_at",
)
_SELECT_CUSTOMER = (
    "SELECT id, external_id, system_of_record, name, description, status, "
    "last_synced_at FROM party_customer"
)

_PARTY_ROLE_COLUMNS = (
    "id",
    "external_id",
    "system_of_record",
    "name",
    "role",
    "customer_external_id",
    "attributes",
    "status",
    "last_synced_at",
)
_SELECT_PARTY_ROLE = (
    "SELECT id, external_id, system_of_record, name, role, customer_external_id, "
    "attributes, status, last_synced_at FROM party_role"
)

_ACCOUNT_COLUMNS = (
    "id",
    "external_id",
    "system_of_record",
    "name",
    "account_type",
    "state",
    "customer_external_id",
    "last_synced_at",
)
_SELECT_ACCOUNT = (
    "SELECT id, external_id, system_of_record, name, account_type, state, "
    "customer_external_id, last_synced_at FROM party_account"
)

_INTERACTION_COLUMNS = (
    "id",
    "party_external_id",
    "order_id",
    "type",
    "timestamp",
    "content",
    "recorded_by",
    "created_at",
)
_SELECT_INTERACTION = (
    "SELECT id, party_external_id, order_id, type, timestamp, content, "
    "recorded_by, created_at FROM party_interaction"
)

_SYNC_RUN_COLUMNS = (
    "id",
    "sync_trigger",
    "scope",
    "status",
    "reason",
    "counts",
    "correlation_id",
    "started_at",
    "finished_at",
)
_SELECT_SYNC_RUN = (
    "SELECT id, sync_trigger, scope, status, reason, counts, correlation_id, "
    "started_at, finished_at FROM party_sync_run"
)


# --------------------------------------------------------------------------
# Upserts (keyed on (system_of_record, external_id); UniqueViolation → UPDATE)
# --------------------------------------------------------------------------


def _upsert(
    conn: Executor,
    *,
    select_sql: str,
    insert_sql: str,
    update_sql: str,
    key_params: tuple[Any, ...],
    insert_params: tuple[Any, ...],
    update_params: tuple[Any, ...],
    id_columns: tuple[str, ...],
) -> tuple[dict[str, Any], bool]:
    """The shared upsert work function; returns ``(row, created)``.

    The row is SELECTed first (the sync's diff already needs it); the INSERT
    runs only when the reference is not projected.

    A ``UniqueViolation`` on the INSERT — the lost race (design §2: scheduled
    sweep vs on-demand refresh upserting the same reference) — is **not**
    converted here: real DSQL/Postgres **aborts the transaction** on a
    constraint violation (SQLSTATE 23505), so a follow-up UPDATE in the same
    transaction would raise ``InFailedSqlTransaction`` (test-4). The violation
    propagates to the **transaction boundary**, where the caller
    (:func:`party_account.sync._batch_transaction`) rolls back and retries the
    batch — the retry's SELECT finds the committed row and takes the UPDATE
    path, re-applying the same value (the upsert is idempotent, so the outcome
    is the same either way). OCC conflicts (40001/OC000) are retried inside
    :func:`galaxy_common.db.transaction` itself.
    """
    existing = _rows_of(conn.execute(select_sql, key_params))
    if existing:
        conn.execute(update_sql, update_params)
        rows = _rows_of(conn.execute(select_sql, key_params))
        return _row_to_dict(id_columns, rows[0]), False
    conn.execute(insert_sql, insert_params)
    rows = _rows_of(conn.execute(select_sql, key_params))
    return _row_to_dict(id_columns, rows[0]), True


_INSERT_CUSTOMER = (
    "INSERT INTO party_customer "
    "(id, external_id, system_of_record, name, description, status) "
    "VALUES (%s, %s, %s, %s, %s, %s)"
)
_UPDATE_CUSTOMER = (
    "UPDATE party_customer SET name = %s, description = %s, status = %s, "
    "last_synced_at = now(), updated_at = now() "
    "WHERE system_of_record = %s AND external_id = %s"
)


def upsert_customer(
    conn: Executor,
    *,
    system_of_record: str,
    external_id: str,
    name: str,
    description: str | None,
    status: str | None,
) -> tuple[dict[str, Any], bool]:
    """Upsert one projected customer; returns ``(row, created)``."""
    key = (system_of_record, external_id)
    return _upsert(
        conn,
        select_sql=_SELECT_CUSTOMER
        + " WHERE system_of_record = %s AND external_id = %s",
        insert_sql=_INSERT_CUSTOMER,
        update_sql=_UPDATE_CUSTOMER,
        key_params=key,
        insert_params=(
            str(uuid.uuid4()),
            external_id,
            system_of_record,
            name,
            description,
            status,
        ),
        update_params=(name, description, status, *key),
        id_columns=_CUSTOMER_COLUMNS,
    )


_INSERT_PARTY_ROLE = (
    "INSERT INTO party_role "
    "(id, external_id, system_of_record, name, role, customer_external_id, "
    "attributes, status) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
)
_UPDATE_PARTY_ROLE = (
    "UPDATE party_role SET name = %s, role = %s, customer_external_id = %s, "
    "attributes = %s, status = %s, last_synced_at = now(), "
    "updated_at = now() WHERE system_of_record = %s AND external_id = %s"
)


def upsert_party_role(
    conn: Executor,
    *,
    system_of_record: str,
    external_id: str,
    name: str,
    role: str | None,
    customer_external_id: str,
    attributes: dict[str, Any],
    status: str | None,
) -> tuple[dict[str, Any], bool]:
    """Upsert one projected party role; returns ``(row, created)``.

    ``attributes`` is the opaque jsonb (the TMF ``characteristic[]``) — the
    sync's diff compares it **before** calling this (design §3).
    """
    key = (system_of_record, external_id)
    attributes_json = json.dumps(attributes)
    return _upsert(
        conn,
        select_sql=_SELECT_PARTY_ROLE
        + " WHERE system_of_record = %s AND external_id = %s",
        insert_sql=_INSERT_PARTY_ROLE,
        update_sql=_UPDATE_PARTY_ROLE,
        key_params=key,
        insert_params=(
            str(uuid.uuid4()),
            external_id,
            system_of_record,
            name,
            role,
            customer_external_id,
            attributes_json,
            status,
        ),
        update_params=(
            name,
            role,
            customer_external_id,
            attributes_json,
            status,
            *key,
        ),
        id_columns=_PARTY_ROLE_COLUMNS,
    )


_INSERT_ACCOUNT = (
    "INSERT INTO party_account "
    "(id, external_id, system_of_record, name, account_type, state, "
    "customer_external_id) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s)"
)
_UPDATE_ACCOUNT = (
    "UPDATE party_account SET name = %s, account_type = %s, state = %s, "
    "customer_external_id = %s, last_synced_at = now(), updated_at = now() "
    "WHERE system_of_record = %s AND external_id = %s"
)


def upsert_account(
    conn: Executor,
    *,
    system_of_record: str,
    external_id: str,
    name: str,
    account_type: str | None,
    state: str | None,
    customer_external_id: str,
) -> tuple[dict[str, Any], bool]:
    """Upsert one projected billing account; returns ``(row, created)``."""
    key = (system_of_record, external_id)
    return _upsert(
        conn,
        select_sql=_SELECT_ACCOUNT
        + " WHERE system_of_record = %s AND external_id = %s",
        insert_sql=_INSERT_ACCOUNT,
        update_sql=_UPDATE_ACCOUNT,
        key_params=key,
        insert_params=(
            str(uuid.uuid4()),
            external_id,
            system_of_record,
            name,
            account_type,
            state,
            customer_external_id,
        ),
        update_params=(name, account_type, state, customer_external_id, *key),
        id_columns=_ACCOUNT_COLUMNS,
    )


# --------------------------------------------------------------------------
# Direct-item reads (by platform id and by external id)
# --------------------------------------------------------------------------


def get_customer_by_id(conn: Executor, customer_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_CUSTOMER + " WHERE id = %s", (customer_id,)))
    return _row_to_dict(_CUSTOMER_COLUMNS, rows[0]) if rows else None


def customers_by_external_id(
    conn: Executor, external_id: str
) -> list[dict[str, Any]]:
    """All customers with this external id, ordered by ``system_of_record``.

    The design allows the same external id under two systems of record
    (UNIQUE is ``(system_of_record, external_id)``), so this returns
    **every** match — the caller decides how to handle ambiguity; no row is
    ever picked arbitrarily (CR-2)."""
    rows = _rows_of(
        conn.execute(
            _SELECT_CUSTOMER + " WHERE external_id = %s ORDER BY system_of_record",
            (external_id,),
        )
    )
    return [_row_to_dict(_CUSTOMER_COLUMNS, row) for row in rows]


def get_party_role_by_id(conn: Executor, role_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_PARTY_ROLE + " WHERE id = %s", (role_id,)))
    return _row_to_dict(_PARTY_ROLE_COLUMNS, rows[0]) if rows else None


def party_roles_by_external_id(
    conn: Executor, external_id: str
) -> list[dict[str, Any]]:
    """All party roles with this external id, ordered by ``system_of_record``
    (ambiguity is the caller's decision — CR-2, see
    :func:`customers_by_external_id`)."""
    rows = _rows_of(
        conn.execute(
            _SELECT_PARTY_ROLE + " WHERE external_id = %s ORDER BY system_of_record",
            (external_id,),
        )
    )
    return [_row_to_dict(_PARTY_ROLE_COLUMNS, row) for row in rows]


def get_account_by_id(conn: Executor, account_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_ACCOUNT + " WHERE id = %s", (account_id,)))
    return _row_to_dict(_ACCOUNT_COLUMNS, rows[0]) if rows else None


def accounts_by_external_id(
    conn: Executor, external_id: str
) -> list[dict[str, Any]]:
    """All accounts with this external id, ordered by ``system_of_record``
    (ambiguity is the caller's decision — CR-2, see
    :func:`customers_by_external_id`)."""
    rows = _rows_of(
        conn.execute(
            _SELECT_ACCOUNT + " WHERE external_id = %s ORDER BY system_of_record",
            (external_id,),
        )
    )
    return [_row_to_dict(_ACCOUNT_COLUMNS, row) for row in rows]


# --------------------------------------------------------------------------
# Collection reads (paging + filters + the PM row-filter, ICA-09)
# --------------------------------------------------------------------------


def _paged_query(
    conn: Executor,
    *,
    select_sql: str,
    count_sql: str,
    order_by: str,
    where: list[str],
    params: list[Any],
    offset: int,
    limit: int,
) -> tuple[int, list[tuple[Any, ...]]]:
    """The shared paged collection query (filters + row-filter pushed into SQL)."""
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    total_rows = _rows_of(conn.execute(count_sql + clause, params))
    total = int(total_rows[0][0]) if total_rows else 0
    rows = _rows_of(
        conn.execute(
            select_sql + clause + " ORDER BY " + order_by + " LIMIT %s OFFSET %s",
            [*params, limit, offset],
        )
    )
    return total, rows


def list_customers(
    conn: Executor,
    *,
    offset: int = 0,
    limit: int = 50,
    external_id: str | None = None,
    name: str | None = None,
    row_filter: list[str] | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """The customer collection. ``row_filter`` = the PM's assigned customer
    keys (``WHERE external_id = ANY(%s)`` — the customer's own external id is
    its scoping key, ADR-0011); ``None`` = no row-filter (admin/M2M)."""
    where: list[str] = []
    params: list[Any] = []
    if external_id is not None:
        where.append("external_id = %s")
        params.append(external_id)
    if name is not None:
        where.append("name = %s")
        params.append(name)
    if row_filter is not None:
        where.append("external_id = ANY(%s)")
        params.append(row_filter)
    total, rows = _paged_query(
        conn,
        select_sql=_SELECT_CUSTOMER,
        order_by="created_at",
        count_sql="SELECT COUNT(*) FROM party_customer",
        where=where,
        params=params,
        offset=offset,
        limit=limit,
    )
    return total, [_row_to_dict(_CUSTOMER_COLUMNS, row) for row in rows]


def list_party_roles(
    conn: Executor,
    *,
    offset: int = 0,
    limit: int = 50,
    external_id: str | None = None,
    name: str | None = None,
    customer_external_id: str | None = None,
    row_filter: list[str] | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """The party-role collection. ``row_filter`` = the PM's assigned customer
    keys (``WHERE customer_external_id = ANY(%s)``)."""
    where: list[str] = []
    params: list[Any] = []
    if external_id is not None:
        where.append("external_id = %s")
        params.append(external_id)
    if name is not None:
        where.append("name = %s")
        params.append(name)
    if customer_external_id is not None:
        where.append("customer_external_id = %s")
        params.append(customer_external_id)
    if row_filter is not None:
        where.append("customer_external_id = ANY(%s)")
        params.append(row_filter)
    total, rows = _paged_query(
        conn,
        select_sql=_SELECT_PARTY_ROLE,
        order_by="created_at",
        count_sql="SELECT COUNT(*) FROM party_role",
        where=where,
        params=params,
        offset=offset,
        limit=limit,
    )
    return total, [_row_to_dict(_PARTY_ROLE_COLUMNS, row) for row in rows]


def list_accounts(
    conn: Executor,
    *,
    offset: int = 0,
    limit: int = 50,
    external_id: str | None = None,
    name: str | None = None,
    customer_external_id: str | None = None,
    row_filter: list[str] | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """The account collection. ``row_filter`` = the PM's assigned customer
    keys (``WHERE customer_external_id = ANY(%s)``)."""
    where: list[str] = []
    params: list[Any] = []
    if external_id is not None:
        where.append("external_id = %s")
        params.append(external_id)
    if name is not None:
        where.append("name = %s")
        params.append(name)
    if customer_external_id is not None:
        where.append("customer_external_id = %s")
        params.append(customer_external_id)
    if row_filter is not None:
        where.append("customer_external_id = ANY(%s)")
        params.append(row_filter)
    total, rows = _paged_query(
        conn,
        select_sql=_SELECT_ACCOUNT,
        order_by="created_at",
        count_sql="SELECT COUNT(*) FROM party_account",
        where=where,
        params=params,
        offset=offset,
        limit=limit,
    )
    return total, [_row_to_dict(_ACCOUNT_COLUMNS, row) for row in rows]


# --------------------------------------------------------------------------
# Resolution reads (= ANY(<refs>), optionally row-filtered — design §4)
# --------------------------------------------------------------------------


def party_roles_by_external_ids(
    conn: Executor,
    external_ids: list[str],
    *,
    row_filter: list[str] | None = None,
) -> list[dict[str, Any]]:
    """The resolution read on ``party_role``: ``WHERE external_id = ANY(%s)``.

    ``row_filter`` (a User principal's assigned customer keys on the sync REST
    path — TM-PA-02) adds ``AND customer_external_id = ANY(%s)``; a match
    outside the filter is not returned, so the handler reports it
    ``notFound`` (indistinguishable from unknown — no existence leak).
    """
    params: list[Any] = [external_ids]
    where = "external_id = ANY(%s)"
    if row_filter is not None:
        where += " AND customer_external_id = ANY(%s)"
        params.append(row_filter)
    rows = _rows_of(
        conn.execute(
            _SELECT_PARTY_ROLE + " WHERE " + where + " ORDER BY created_at",
            params,
        )
    )
    return [_row_to_dict(_PARTY_ROLE_COLUMNS, row) for row in rows]


def accounts_by_external_ids(
    conn: Executor,
    external_ids: list[str],
    *,
    row_filter: list[str] | None = None,
) -> list[dict[str, Any]]:
    """The resolution read on ``party_account`` (same row-filter rule)."""
    params: list[Any] = [external_ids]
    where = "external_id = ANY(%s)"
    if row_filter is not None:
        where += " AND customer_external_id = ANY(%s)"
        params.append(row_filter)
    rows = _rows_of(
        conn.execute(
            _SELECT_ACCOUNT + " WHERE " + where + " ORDER BY created_at",
            params,
        )
    )
    return [_row_to_dict(_ACCOUNT_COLUMNS, row) for row in rows]


def existing_party_roles(
    conn: Executor,
    system_of_record: str,
    external_ids: list[str],
) -> dict[str, dict[str, Any]]:
    """The projected party roles for a sync batch, keyed by ``external_id``.

    The sync's diff input (design §3): not present → INSERT + create event;
    present with differing ``attributes`` → UPDATE + attribute-change event;
    present unchanged → touch only.
    """
    rows = _rows_of(
        conn.execute(
            _SELECT_PARTY_ROLE
            + " WHERE system_of_record = %s AND external_id = ANY(%s)",
            (system_of_record, external_ids),
        )
    )
    return {str(row[1]): _row_to_dict(_PARTY_ROLE_COLUMNS, row) for row in rows}


# --------------------------------------------------------------------------
# Interactions (design §4)
# --------------------------------------------------------------------------


def insert_interaction(
    conn: Executor,
    *,
    party_external_id: str,
    order_id: str | None,
    interaction_type: str,
    timestamp: datetime,
    content: str,
    recorded_by: str,
) -> str:
    """Insert one ``party_interaction`` row; return its id.

    The ``Idempotency-Key`` guard is the delivered gateway (the handler);
    exactly one interaction exists per key.
    """
    interaction_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO party_interaction "
        "(id, party_external_id, order_id, type, timestamp, content, "
        "recorded_by) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (
            interaction_id,
            party_external_id,
            order_id,
            interaction_type,
            timestamp,
            content,
            recorded_by,
        ),
    )
    return interaction_id


def get_interaction_by_id(conn: Executor, interaction_id: str) -> dict[str, Any] | None:
    rows = _rows_of(
        conn.execute(_SELECT_INTERACTION + " WHERE id = %s", (interaction_id,))
    )
    return _row_to_dict(_INTERACTION_COLUMNS, rows[0]) if rows else None


def list_interactions(
    conn: Executor,
    *,
    offset: int = 0,
    limit: int = 50,
    party_external_id: str | None = None,
    order_id: str | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """The interaction collection (both filters are typed, indexed columns)."""
    where: list[str] = []
    params: list[Any] = []
    if party_external_id is not None:
        where.append("party_external_id = %s")
        params.append(party_external_id)
    if order_id is not None:
        where.append("order_id = %s")
        params.append(order_id)
    total, rows = _paged_query(
        conn,
        select_sql=_SELECT_INTERACTION,
        order_by="created_at",
        count_sql="SELECT COUNT(*) FROM party_interaction",
        where=where,
        params=params,
        offset=offset,
        limit=limit,
    )
    return total, [_row_to_dict(_INTERACTION_COLUMNS, row) for row in rows]


# --------------------------------------------------------------------------
# Sync-run records (the failure-isolation ledger — design §3)
# --------------------------------------------------------------------------


def insert_sync_run(
    conn: Executor,
    *,
    sync_trigger: str,
    scope: str,
    correlation_id: str | None,
) -> str:
    """INSERT the ``running`` sync-run record **before** the pulls; return its id."""
    run_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO party_sync_run (id, sync_trigger, scope, status, "
        "correlation_id) VALUES (%s, %s, %s, 'running', %s)",
        (run_id, sync_trigger, scope, correlation_id),
    )
    return run_id


def finish_sync_run(
    conn: Executor,
    run_id: str,
    *,
    status: str,
    reason: str | None = None,
    counts: dict[str, Any] | None = None,
) -> None:
    """UPDATE the run to ``completed`` (with counts) or ``failed`` (with reason)."""
    conn.execute(
        "UPDATE party_sync_run SET status = %s, reason = %s, counts = %s, "
        "finished_at = now() WHERE id = %s",
        (status, reason, json.dumps(counts) if counts is not None else None, run_id),
    )


def reconcile_stale_sync_runs(conn: Executor, *, older_than: datetime) -> None:
    """Mark ``running`` sync-run records older than ``older_than`` as
    ``failed`` with reason ``Interrupted`` (CR-3).

    A sync interrupted mid-flight (e.g. the API Lambda killed at its timeout
    during an on-demand trigger) would otherwise leave a permanently
    ``running`` ledger record — misleading in the operations cockpit. Every
    run reconciles stale records at start; a legitimately running concurrent
    sync is younger than the staleness bound and is left untouched."""
    conn.execute(
        "UPDATE party_sync_run SET status = 'failed', reason = 'Interrupted', "
        "finished_at = now() WHERE status = %s AND started_at < %s",
        ("running", older_than),
    )


def get_sync_run_by_id(conn: Executor, run_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_SYNC_RUN + " WHERE id = %s", (run_id,)))
    return _row_to_dict(_SYNC_RUN_COLUMNS, rows[0]) if rows else None


def list_sync_runs(
    conn: Executor,
    *,
    offset: int = 0,
    limit: int = 50,
    sync_trigger: str | None = None,
    status: str | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """The sync-run collection (newest-first stable paging on ``started_at``)."""
    where: list[str] = []
    params: list[Any] = []
    if sync_trigger is not None:
        where.append("sync_trigger = %s")
        params.append(sync_trigger)
    if status is not None:
        where.append("status = %s")
        params.append(status)
    total, rows = _paged_query(
        conn,
        select_sql=_SELECT_SYNC_RUN,
        order_by="started_at DESC",
        count_sql="SELECT COUNT(*) FROM party_sync_run",
        where=where,
        params=params,
        offset=offset,
        limit=limit,
    )
    return total, [_row_to_dict(_SYNC_RUN_COLUMNS, row) for row in rows]


# --------------------------------------------------------------------------
# Outbox publish mark (conditional — OCC-safe by construction)
# --------------------------------------------------------------------------


def mark_outbox_published(conn: Executor, row_id: str) -> None:
    """``UPDATE … WHERE id = %s AND published_at IS NULL`` — the conditional
    publish mark (OCC-safe by construction: a concurrent publisher or the
    sweeper marking the same row cannot double-publish — the second UPDATE
    matches no row; and a double-publish is effect-free anyway, consumers
    dedupe on ``eventId``)."""
    conn.execute(
        "UPDATE party_account_outbox SET published_at = now() "
        "WHERE id = %s AND published_at IS NULL",
        (row_id,),
    )
