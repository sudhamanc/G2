"""Parameterized SQL work functions for :func:`galaxy_common.db.transaction`
(design §2 — task 2.3).

Every value is a bound parameter — no f-string SQL anywhere (threat-model T4).
Dynamically composed statements (paged collections, inserts, dynamic patches)
go through the validated ``galaxy_common.db`` helpers (ADR-0033); the remaining
``+`` forms are statically-constant concatenation (§E.1(f)). The fixed SQL
vocabulary the in-memory fake understands: INSERT / SELECT with WHERE
(``= %s``, ``= ANY(%s)``, ``IS [NOT] NULL``) / ORDER BY / LIMIT / OFFSET /
COUNT / UPDATE with ``now()`` literals.

Concurrency (design §2 OCC table):

- **Serialization conflicts (40001/OC000)** retry inside
  :func:`galaxy_common.db.transaction` itself;
- **Lost races (23505 UniqueViolation)** on the partial unique index / the
  unique constraints are **not** converted here: real DSQL aborts the
  transaction, so the violation propagates to the transaction boundary, which
  rolls back and retries (bounded — :func:`project_management.projection.
  run_transaction`); the retry's SELECT-first find-or-create observes the
  committed winner (idempotent).
- **Status transitions** are guarded updates
  (``UPDATE … WHERE id = %s AND status = %s``, rows_affected checked) — a
  concurrent patch that moved the status first matches no row and the caller
  re-validates (T10).
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from galaxy_common.db import (
    Executor,
    _rows_of,
    count_from,
    insert_into,
    select_from,
    update_from,
)

logger = logging.getLogger(__name__)

#: The per-table row-filter cap of :func:`audit_entity_ids_under_projects`
#: (RC-AUD-6): beyond it the collection read truncates — fail-closed (entries
#: hidden, never leaked). Hitting the cap is logged so the truncation is
#: observable.
_AUDIT_ROW_FILTER_CAP = 10000

#: The closed project-management derived-status vocabulary (add-four-date-model
#: / ADR-0042; the 0129/0134/0139 CHECK constraint). The milestone list's
#: ``derived_status`` filter accepts only these values.
PROJECT_DERIVED_STATUSES: frozenset[str] = frozenset(
    {
        "complete",
        "cancelled",
        "rejected",
        "jeopardyHeld",
        "overdue",
        "atRisk",
        "onTrack",
    }
)

__all__ = [
    "PROJECT_DERIVED_STATUSES",
    "assign_project_to_group",
    "assign_project_to_person",
    "audit_entity_exists",
    "audit_entity_ids_under_projects",
    "audit_entity_project_customer",
    "bump_document_header",
    "claim_project",
    "count_unassigned_projects",
    "delete_assignment_rule",
    "delete_document_requirement",
    "delete_note",
    "eligible_group_statements",
    "eligible_person_statements",
    "find_appointment_by_source",
    "find_or_create_milestone",
    "find_or_create_order",
    "find_or_create_order_item",
    "find_or_create_orderfeed_project",
    "find_or_create_site",
    "get_appointment_by_id",
    "get_assignment_rule_by_id",
    "get_document_header_by_id",
    "get_document_header_by_identity",
    "get_document_requirement_by_id",
    "get_document_requirement_by_pair",
    "get_document_version",
    "get_milestone_by_id",
    "get_milestone_by_order",
    "get_note_by_id",
    "get_order_by_order_id",
    "get_order_by_row_id",
    "get_order_id_by_row",
    "get_order_item",
    "get_order_items",
    "get_order_items_for_orders",
    "get_orders_by_row_ids",
    "get_project_by_id",
    "get_project_ids_by_customer",
    "get_project_ids_by_customers",
    "get_ra_item_by_id",
    "get_site_by_code",
    "get_site_by_id",
    "get_status_report_by_id",
    "get_task_by_id",
    "group_queue_where",
    "guarded_status_update",
    "insert_appointment",
    "insert_assignment_history",
    "insert_assignment_rule",
    "insert_document_header",
    "insert_document_requirement",
    "insert_document_version",
    "insert_flowback_appointment",
    "insert_flowback_rejection",
    "insert_manual_project",
    "insert_note",
    "insert_ra_item",
    "insert_status_report",
    "insert_task",
    "item_states_for_order",
    "item_states_for_site",
    "jeopardy_rollup_inputs",
    "link_order_site",
    "list_active_assignment_rules",
    "list_appointments",
    "list_assignment_rules",
    "list_audit_records",
    "list_document_requirements",
    "list_document_versions",
    "list_document_versions_by_ids",
    "list_documents",
    "list_enabled_requirements_for_specs",
    "list_group_queue",
    "list_milestones",
    "list_notes",
    "list_orders_for_project",
    "list_project_scope_documents",
    "list_projects",
    "list_ra_items",
    "list_site_scope_documents",
    "list_sites",
    "list_status_reports",
    "list_tasks",
    "list_unassigned_projects",
    "order_ids_for_site",
    "order_rows_for_site",
    "patch_appointment",
    "report_projection_rows",
    "set_order_item_jeopardy",
    "set_report_export_key",
    "site_ids_for_order",
    "transition_appointment",
    "upcoming_appointments",
    "update_assignment_rule",
    "update_milestone_achieved",
    "update_milestone_forecast_override",
    "update_milestone_four_dates",
    "update_milestone_jeopardy",
    "update_order_dates",
    "update_order_item_forecast_override",
    "update_order_item_four_dates",
    "update_order_item_states",
    "update_order_snapshot",
    "update_order_state",
    "update_project",
    "update_ra_item",
    "update_site_four_dates",
    "update_site_rollup",
    "update_task",
]


# --------------------------------------------------------------------------
# Row mapping helpers
# --------------------------------------------------------------------------


def _row_to_dict(columns: tuple[str, ...], row: tuple[Any, ...]) -> dict[str, Any]:
    return dict(zip(columns, row, strict=True))


def _rowcount_of(result: Any) -> int:
    rowcount = getattr(result, "rowcount", None)
    return rowcount if isinstance(rowcount, int) else 0


_PROJECT_COLUMNS = (
    "id",
    "customer_external_id",
    "name",
    "description",
    "state",
    "source",
    "created_at",
    "updated_at",
    # add-pm-assignment-and-checklists (design › Data model › M01): the
    # ownership key (nullable — the OCC-conditional claim key) and the
    # execution-readiness attribute.
    "owner_user_id",
    # assign-projects-through-user-groups (task 4.1; design › D1, Data model):
    # the nullable group-owner column beside owner_user_id — one owner at a
    # time (owner_user_id IS NULL OR owner_group_id IS NULL, migration 0161).
    "owner_group_id",
    "execution_readiness",
)
_SELECT_PROJECT = (
    "SELECT id, customer_external_id, name, description, state, source, "
    "created_at, updated_at, owner_user_id, owner_group_id, "
    "execution_readiness "
    "FROM project_customer_project"
)

_SITE_COLUMNS = (
    "id",
    "customer_project_id",
    "site_code",
    "site_name",
    "place_ref",
    "rolled_up_status",
    # add-four-date-model (task 4.3): the site-level four dates, SLA basis,
    # site lead time and derived status (0136) — nullable, no DEFAULT; legacy
    # rows read NULL.
    "requested_date",
    "committed_date",
    "computed_forecast_date",
    "actual_date",
    "sla_basis_date",
    "sla_basis_source",
    "site_lead_time_days",
    "derived_status",
    "created_at",
    "updated_at",
)
_SELECT_SITE = (
    "SELECT id, customer_project_id, site_code, site_name, place_ref, "
    "rolled_up_status, requested_date, committed_date, computed_forecast_date, "
    "actual_date, sla_basis_date, sla_basis_source, site_lead_time_days, "
    "derived_status, created_at, updated_at FROM project_site"
)

_ORDER_COLUMNS = (
    "id",
    "customer_project_id",
    "order_id",
    "order_state",
    "requested_completion_date",
    # add-four-date-model (task 4.3): the order snapshot columns (0123) —
    # nullable, no DEFAULT; legacy rows read NULL.
    "acceptance_date",
    "lead_time_days",
    "expected_completion_date",
    "product_dependencies",
    "created_at",
    "updated_at",
)
_SELECT_ORDER = (
    "SELECT id, customer_project_id, order_id, order_state, "
    "requested_completion_date, acceptance_date, lead_time_days, "
    "expected_completion_date, product_dependencies, created_at, updated_at "
    "FROM project_order"
)


def _decode_jsonb(value: Any) -> Any:
    """The jsonb read tolerance for test doubles: psycopg returns parsed
    jsonb objects, while an in-memory fake may hand back the JSON text for a
    column it does not know as jsonb. ``None`` stays ``None``."""
    if isinstance(value, str):
        return json.loads(value)
    return value


def _order_from_row(row: tuple[Any, ...]) -> dict[str, Any]:
    """Map a ``project_order`` row; ``product_dependencies`` is the opaque
    jsonb edge snapshot (a list of ``{itemId, dependsOnItemId,
    relationshipType}``) and never filtered in SQL."""
    mapped = _row_to_dict(_ORDER_COLUMNS, row)
    mapped["product_dependencies"] = _decode_jsonb(mapped["product_dependencies"])
    return mapped


_ORDER_ITEM_COLUMNS = (
    "id",
    "order_project_id",
    "order_item_id",
    "state",
    "jeopardy",
    "jeopardy_reason",
    # add-four-date-model (task 4.3): the site-service four dates, SLA basis,
    # derived status and the four PM forecast-override columns (0126) —
    # nullable, no DEFAULT; legacy rows read NULL.
    "requested_date",
    "committed_date",
    "computed_forecast_date",
    "actual_date",
    "sla_basis_date",
    "sla_basis_source",
    "derived_status",
    "forecast_override_date",
    "forecast_override_reason",
    "forecast_override_actor",
    "forecast_override_at",
    "created_at",
    "updated_at",
)
_SELECT_ORDER_ITEM = (
    "SELECT id, order_project_id, order_item_id, state, jeopardy, "
    "jeopardy_reason, requested_date, committed_date, computed_forecast_date, "
    "actual_date, sla_basis_date, sla_basis_source, derived_status, "
    "forecast_override_date, forecast_override_reason, forecast_override_actor, "
    "forecast_override_at, created_at, updated_at FROM project_order_item"
)

_MILESTONE_COLUMNS = (
    "id",
    "customer_project_id",
    "order_project_id",
    "name",
    "due_date",
    "state",
    "jeopardy",
    "jeopardy_reason",
    "achieved_at",
    # add-four-date-model (task 4.3): the same four-date/derived-status/
    # override set as project_order_item (0131) — nullable, no DEFAULT;
    # legacy rows read NULL. ``due_date`` stays the requested-date alias and
    # ``achieved_at`` the actual-date alias.
    "requested_date",
    "committed_date",
    "computed_forecast_date",
    "actual_date",
    "sla_basis_date",
    "sla_basis_source",
    "derived_status",
    "forecast_override_date",
    "forecast_override_reason",
    "forecast_override_actor",
    "forecast_override_at",
    "created_at",
    "updated_at",
)
_SELECT_MILESTONE = (
    "SELECT id, customer_project_id, order_project_id, name, due_date, state, "
    "jeopardy, jeopardy_reason, achieved_at, requested_date, committed_date, "
    "computed_forecast_date, actual_date, sla_basis_date, sla_basis_source, "
    "derived_status, forecast_override_date, forecast_override_reason, "
    "forecast_override_actor, forecast_override_at, created_at, updated_at "
    "FROM project_milestone"
)

_RA_ITEM_COLUMNS = (
    "id",
    "customer_project_id",
    "site_id",
    "ra_type",
    "title",
    "description",
    "owner",
    "status",
    "due_date",
    "transitions",
    "created_by",
    "created_at",
    "updated_at",
)
_SELECT_RA_ITEM = (
    "SELECT id, customer_project_id, site_id, ra_type, title, description, "
    "owner, status, due_date, transitions, created_by, created_at, updated_at "
    "FROM project_ra_item"
)

_TASK_COLUMNS = (
    "id",
    "customer_project_id",
    "site_id",
    "title",
    "description",
    "owner",
    "status",
    "due_date",
    "transitions",
    "created_by",
    "created_at",
    "updated_at",
)
_SELECT_TASK = (
    "SELECT id, customer_project_id, site_id, title, description, owner, "
    "status, due_date, transitions, created_by, created_at, updated_at "
    "FROM project_task"
)


def _paged_query(
    conn: Executor,
    *,
    table: str,
    columns: tuple[str, ...],
    where: Sequence[str],
    params: Sequence[Any],
    order_by: Sequence[str],
    offset: int,
    limit: int,
) -> tuple[int, list[dict[str, Any]]]:
    """The shared paged collection query (count + page, parameterized).

    Both statements are composed through the validated ``galaxy_common.db``
    helpers (ADR-0033) before anything executes: identifiers fail closed and
    each ``order_by`` term passes ``order_by_clause`` at composition time
    (threat-model E-1) — a dynamic term can never compose."""
    page_sql = select_from(
        columns, table, where=where, order_by=order_by, limit_offset=True
    )
    count_sql = count_from(table, where=where)
    count_rows = _rows_of(conn.execute(count_sql, tuple(params)))
    total = int(count_rows[0][0]) if count_rows else 0
    rows = _rows_of(conn.execute(page_sql, (*params, limit, offset)))
    return total, [_row_to_dict(columns, row) for row in rows]


# --------------------------------------------------------------------------
# project_customer_project
# --------------------------------------------------------------------------


_INSERT_ORDERFEED_PROJECT = (
    "INSERT INTO project_customer_project "
    "(id, customer_external_id, name, description, state, source, "
    "owner_user_id, execution_readiness) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
)
_SELECT_ACTIVE_ORDERFEED = (
    _SELECT_PROJECT + " WHERE customer_external_id = %s AND source = 'orderFeed' "
    "AND state = 'active'"
)


def find_or_create_orderfeed_project(
    conn: Executor, *, customer_external_id: str, name: str
) -> tuple[dict[str, Any], bool]:
    """The D2 find-or-create: the customer's **active** ``orderFeed`` project.

    SELECT-first; the INSERT runs only when none exists. A concurrent create
    that wins the race raises ``UniqueViolation`` on the partial unique index
    (0009) — it propagates to the transaction boundary (rollback + bounded
    retry re-reads the committed winner; design §2 OCC table).

    The new project starts **unassigned** (``owner_user_id`` NULL — it lands in
    the unassigned queue unless rule-based assignment claims it post-commit)
    and ``execution_readiness='pending'`` (add-pm-assignment-and-checklists,
    M01)."""
    existing = _rows_of(conn.execute(_SELECT_ACTIVE_ORDERFEED, (customer_external_id,)))
    if existing:
        return _row_to_dict(_PROJECT_COLUMNS, existing[0]), False
    new_id = str(uuid.uuid4())
    conn.execute(
        _INSERT_ORDERFEED_PROJECT,
        (
            new_id,
            customer_external_id,
            name,
            None,
            "active",
            "orderFeed",
            None,
            "pending",
        ),
    )
    rows = _rows_of(conn.execute(_SELECT_ACTIVE_ORDERFEED, (customer_external_id,)))
    return _row_to_dict(_PROJECT_COLUMNS, rows[0]), True


_INSERT_MANUAL_PROJECT = (
    "INSERT INTO project_customer_project "
    "(id, customer_external_id, name, description, state, source, "
    "owner_user_id, execution_readiness) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
)


def insert_manual_project(
    conn: Executor,
    *,
    project_id: str,
    customer_external_id: str,
    name: str,
    description: str | None,
) -> dict[str, Any]:
    """The PM-created manual project (orders never auto-join it — D2). It
    starts unassigned + ``execution_readiness='pending'`` (M01)."""
    conn.execute(
        _INSERT_MANUAL_PROJECT,
        (
            project_id,
            customer_external_id,
            name,
            description,
            "active",
            "manual",
            None,
            "pending",
        ),
    )
    rows = _rows_of(
        conn.execute(
            _SELECT_PROJECT + " WHERE id = %s",
            (project_id,),
        )
    )
    return _row_to_dict(_PROJECT_COLUMNS, rows[0])


def get_project_by_id(conn: Executor, project_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_PROJECT + " WHERE id = %s", (project_id,)))
    if not rows:
        return None
    return _row_to_dict(_PROJECT_COLUMNS, rows[0])


_UPDATE_PROJECT = (
    "UPDATE project_customer_project SET name = %s, description = %s, "
    "state = %s, updated_at = now() WHERE id = %s"
)


def update_project(
    conn: Executor,
    *,
    project_id: str,
    name: str,
    description: str | None,
    state: str,
) -> dict[str, Any]:
    conn.execute(_UPDATE_PROJECT, (name, description, state, project_id))
    rows = _rows_of(conn.execute(_SELECT_PROJECT + " WHERE id = %s", (project_id,)))
    return _row_to_dict(_PROJECT_COLUMNS, rows[0])


def get_project_ids_by_customer(conn: Executor, customer_external_id: str) -> list[str]:
    """The project ids of one customer (the PM sub-resource row-filter)."""
    rows = _rows_of(
        conn.execute(
            "SELECT id FROM project_customer_project WHERE customer_external_id = %s",
            (customer_external_id,),
        )
    )
    return [str(row[0]) for row in rows]


def get_project_ids_by_customers(
    conn: Executor, customer_external_ids: Sequence[str]
) -> list[str]:
    """The project ids of a set of customers in one parameterized query.

    The PM sub-resource row-filter for a multi-customer scope: one
    ``ANY(%s)`` read instead of one query per assigned customer. An empty
    input issues no query."""
    if not customer_external_ids:
        return []
    rows = _rows_of(
        conn.execute(
            "SELECT id FROM project_customer_project "
            "WHERE customer_external_id = ANY(%s)",
            (list(customer_external_ids),),
        )
    )
    return [str(row[0]) for row in rows]


#: The additive ``ownerGroupId`` collection filter predicate (assign-projects-
#: through-user-groups, task 4.1; design › Data model › Repository and domain
#: SQL): the group-deletion guard and the group-scoped project reads filter the
#: collection and its count by the owning group's id, bound as a parameter.
_OWNER_GROUP_PREDICATE = "owner_group_id = %s"


def list_projects(
    conn: Executor,
    *,
    offset: int = 0,
    limit: int = 50,
    customer_external_id: str | None = None,
    state: str | None = None,
    row_filter: list[str] | None = None,
    owner_group_id: str | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """The customer-project collection. ``row_filter`` = the PM's assigned
    customer keys (``WHERE customer_external_id = ANY(%s)`` — the typed
    PM-scoping column, 0010); ``None`` = no row-filter (admin/M2M).
    ``owner_group_id`` narrows to one owning user group (additive filter,
    applied to the page and its count from the constant predicate)."""
    where: list[str] = []
    params: list[Any] = []
    if customer_external_id is not None:
        where.append("customer_external_id = %s")
        params.append(customer_external_id)
    if state is not None:
        where.append("state = %s")
        params.append(state)
    if row_filter is not None:
        where.append("customer_external_id = ANY(%s)")
        params.append(row_filter)
    if owner_group_id is not None:
        where.append(_OWNER_GROUP_PREDICATE)
        params.append(owner_group_id)
    total, rows = _paged_query(
        conn,
        table="project_customer_project",
        columns=_PROJECT_COLUMNS,
        where=where,
        params=params,
        order_by=("created_at",),
        offset=offset,
        limit=limit,
    )
    return total, rows


# --------------------------------------------------------------------------
# project_site / project_order_site
# --------------------------------------------------------------------------


_SELECT_SITE_BY_CODE = (
    _SELECT_SITE + " WHERE customer_project_id = %s AND site_code = %s"
)
_INSERT_SITE = (
    "INSERT INTO project_site (id, customer_project_id, site_code, site_name, "
    "place_ref, rolled_up_status) VALUES (%s, %s, %s, %s, %s, %s)"
)


def find_or_create_site(
    conn: Executor,
    *,
    project_id: str,
    site_code: str,
    site_name: str,
    place_ref: dict[str, Any],
) -> tuple[dict[str, Any], bool]:
    """The D6 find-or-create: the ``(project, site_code)`` site. Two orders
    naming the same site join the same project site. A concurrent create
    raises ``UniqueViolation`` on ``uq_project_site_code`` — it propagates to
    the transaction boundary (bounded retry re-reads the winner)."""
    existing = _rows_of(conn.execute(_SELECT_SITE_BY_CODE, (project_id, site_code)))
    if existing:
        return _row_to_dict(_SITE_COLUMNS, existing[0]), False
    conn.execute(
        _INSERT_SITE,
        (
            str(uuid.uuid4()),
            project_id,
            site_code,
            site_name,
            json.dumps(place_ref),
            "pending",
        ),
    )
    rows = _rows_of(conn.execute(_SELECT_SITE_BY_CODE, (project_id, site_code)))
    return _row_to_dict(_SITE_COLUMNS, rows[0]), True


def get_site_by_id(conn: Executor, site_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_SITE + " WHERE id = %s", (site_id,)))
    if not rows:
        return None
    return _row_to_dict(_SITE_COLUMNS, rows[0])


def get_site_by_code(
    conn: Executor, *, customer_project_id: str, site_code: str
) -> dict[str, Any] | None:
    """The (project, site_code) site read (add-appointment-flowback — the
    flowback ingestion resolves the notification's ``siteRef`` and verifies
    it belongs to the project; the delivered ``validate_site_for_project``
    rule)."""
    rows = _rows_of(
        conn.execute(_SELECT_SITE_BY_CODE, (customer_project_id, site_code))
    )
    if not rows:
        return None
    return _row_to_dict(_SITE_COLUMNS, rows[0])


_UPDATE_SITE_ROLLUP = (
    "UPDATE project_site SET rolled_up_status = %s, updated_at = now() WHERE id = %s"
)


def update_site_rollup(conn: Executor, *, site_id: str, rolled_up_status: str) -> None:
    conn.execute(_UPDATE_SITE_ROLLUP, (rolled_up_status, site_id))


_UPDATE_SITE_FOUR_DATES = (
    "UPDATE project_site SET requested_date = %s, committed_date = %s, "
    "computed_forecast_date = %s, actual_date = %s, sla_basis_date = %s, "
    "sla_basis_source = %s, site_lead_time_days = %s, derived_status = %s, "
    "updated_at = now() WHERE id = %s"
)


def update_site_four_dates(
    conn: Executor,
    *,
    site_id: str,
    requested_date: datetime | None,
    committed_date: datetime | None,
    computed_forecast_date: datetime | None,
    actual_date: datetime | None,
    sla_basis_date: datetime | None,
    sla_basis_source: str | None,
    site_lead_time_days: int | None,
    derived_status: str | None,
) -> None:
    """Write one site's derived date/status column set (add-four-date-model,
    design › D9): the four dates, SLA basis + source, site lead time and
    derived status. The caller diffs the computed values against the stored
    row and calls this only when a value changed; every value is a bound
    parameter."""
    conn.execute(
        _UPDATE_SITE_FOUR_DATES,
        (
            requested_date,
            committed_date,
            computed_forecast_date,
            actual_date,
            sla_basis_date,
            sla_basis_source,
            site_lead_time_days,
            derived_status,
            site_id,
        ),
    )


def update_site_fields(
    conn: Executor,
    *,
    site_id: str,
    site_name: str | None = None,
    place_ref: dict[str, Any] | None = None,
    rolled_up_status: str | None = None,
) -> None:
    """The site-writer seam's write (add-entity-audit-trail, design ›
    Workflows 7): set the given attribute/state fields on one site. Only the
    fields passed are touched (``None`` = leave unchanged); ``updated_at``
    always advances. Change #9's enrichment write will call this with the
    verified principal's changes; the audit hook lives in the seam
    (:func:`project_management.projection.write_site`), not here."""
    sets: list[str] = []
    params: list[Any] = []
    if site_name is not None:
        sets.append("site_name = %s")
        params.append(site_name)
    if place_ref is not None:
        sets.append("place_ref = %s")
        params.append(json.dumps(place_ref))
    if rolled_up_status is not None:
        sets.append("rolled_up_status = %s")
        params.append(rolled_up_status)
    if not sets:
        return
    sql = update_from(
        "project_site",
        set_fragments=(*sets, "updated_at = now()"),
        where=("id = %s",),
    )
    params.append(site_id)
    conn.execute(sql, tuple(params))


def list_sites(
    conn: Executor,
    *,
    offset: int = 0,
    limit: int = 50,
    customer_project_id: str | None = None,
    project_ids: Sequence[str] | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """The project-site collection. ``project_ids`` = the PM's assigned
    project ids (the sub-resource row-filter — the scoping inherits through
    the project's ``customer_external_id``)."""
    where: list[str] = []
    params: list[Any] = []
    if customer_project_id is not None:
        where.append("customer_project_id = %s")
        params.append(customer_project_id)
    if project_ids is not None:
        where.append("customer_project_id = ANY(%s)")
        params.append(list(project_ids))
    total, rows = _paged_query(
        conn,
        table="project_site",
        columns=_SITE_COLUMNS,
        where=where,
        params=params,
        order_by=("created_at",),
        offset=offset,
        limit=limit,
    )
    return total, rows


_INSERT_ORDER_SITE = (
    "INSERT INTO project_order_site (order_project_id, site_id) VALUES (%s, %s)"
)
_SELECT_ORDER_SITE = (
    "SELECT order_project_id, site_id FROM project_order_site "
    "WHERE order_project_id = %s AND site_id = %s"
)


def link_order_site(conn: Executor, *, order_project_id: str, site_id: str) -> None:
    """The order↔site mapping (find-or-create on the composite PK; a lost
    race raises ``UniqueViolation`` → transaction boundary → bounded retry)."""
    existing = _rows_of(conn.execute(_SELECT_ORDER_SITE, (order_project_id, site_id)))
    if existing:
        return
    conn.execute(_INSERT_ORDER_SITE, (order_project_id, site_id))


def site_ids_for_order(conn: Executor, order_project_id: str) -> list[str]:
    rows = _rows_of(
        conn.execute(
            "SELECT site_id FROM project_order_site WHERE order_project_id = %s",
            (order_project_id,),
        )
    )
    return [str(row[0]) for row in rows]


def order_ids_for_site(conn: Executor, site_id: str) -> list[str]:
    rows = _rows_of(
        conn.execute(
            "SELECT order_project_id FROM project_order_site WHERE site_id = %s",
            (site_id,),
        )
    )
    return [str(row[0]) for row in rows]


# --------------------------------------------------------------------------
# project_order / project_order_item
# --------------------------------------------------------------------------


_SELECT_ORDER_BY_ORDER_ID = _SELECT_ORDER + " WHERE order_id = %s"
_INSERT_ORDER = (
    "INSERT INTO project_order "
    "(id, customer_project_id, order_id, order_state, requested_completion_date) "
    "VALUES (%s, %s, %s, %s, %s)"
)
_UPDATE_ORDER_STATE = (
    "UPDATE project_order SET order_state = %s, requested_completion_date = %s, "
    "updated_at = now() WHERE id = %s"
)


def find_or_create_order(
    conn: Executor,
    *,
    project_id: str,
    order_id: str,
    order_state: str,
    requested_completion_date: datetime | None,
) -> tuple[dict[str, Any], bool]:
    """The order link (unique ``order_id``). An existing link takes the
    current state + requested completion date (the ensure path is idempotent
    under redelivery); a concurrent create raises ``UniqueViolation`` →
    transaction boundary → bounded retry re-reads the winner."""
    existing = _rows_of(conn.execute(_SELECT_ORDER_BY_ORDER_ID, (order_id,)))
    if existing:
        row = _order_from_row(existing[0])
        conn.execute(
            _UPDATE_ORDER_STATE,
            (order_state, requested_completion_date, str(row["id"])),
        )
        rows = _rows_of(conn.execute(_SELECT_ORDER_BY_ORDER_ID, (order_id,)))
        return _order_from_row(rows[0]), False
    new_id = str(uuid.uuid4())
    conn.execute(
        _INSERT_ORDER,
        (new_id, project_id, order_id, order_state, requested_completion_date),
    )
    rows = _rows_of(conn.execute(_SELECT_ORDER_BY_ORDER_ID, (order_id,)))
    return _order_from_row(rows[0]), True


def get_order_by_order_id(conn: Executor, order_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_ORDER_BY_ORDER_ID, (order_id,)))
    if not rows:
        return None
    return _order_from_row(rows[0])


_SELECT_ORDER_BY_ROW_ID = _SELECT_ORDER + " WHERE id = %s"


def get_order_id_by_row(conn: Executor, order_project_id: str) -> str | None:
    """The TMF622 order id of an order link (the milestone resource's
    ``orderId``)."""
    rows = _rows_of(conn.execute(_SELECT_ORDER_BY_ROW_ID, (order_project_id,)))
    if not rows:
        return None
    return str(_order_from_row(rows[0])["order_id"])


def get_order_by_row_id(conn: Executor, order_project_id: str) -> dict[str, Any] | None:
    """The order link row by its primary key (one read — the milestone
    resource needs both the row and its ``order_id``)."""
    rows = _rows_of(conn.execute(_SELECT_ORDER_BY_ROW_ID, (order_project_id,)))
    if not rows:
        return None
    return _order_from_row(rows[0])


def order_rows_for_site(conn: Executor, site_id: str) -> list[dict[str, Any]]:
    """The order rows of the orders covering the site (the per-site
    ``services[]`` view — two parameterized reads, no join)."""
    rows: list[dict[str, Any]] = []
    for order_project_id in order_ids_for_site(conn, site_id):
        order_rows = _rows_of(
            conn.execute(_SELECT_ORDER_BY_ROW_ID, (order_project_id,))
        )
        if order_rows:
            rows.append(_order_from_row(order_rows[0]))
    return rows


def update_order_state(
    conn: Executor,
    *,
    order_project_id: str,
    order_state: str,
    requested_completion_date: datetime | None,
) -> None:
    conn.execute(
        _UPDATE_ORDER_STATE,
        (order_state, requested_completion_date, order_project_id),
    )


_UPDATE_ORDER_DATES = (
    "UPDATE project_order SET requested_completion_date = %s, "
    "expected_completion_date = %s, updated_at = now() WHERE id = %s"
)


def update_order_dates(
    conn: Executor,
    *,
    order_project_id: str,
    requested_completion_date: datetime | None,
    expected_completion_date: datetime | None,
) -> None:
    """Refresh the order's requested and committed dates from the current
    order read (add-four-date-model, D4). Values are bound parameters; the
    row's ``id`` is the only WHERE key."""
    conn.execute(
        _UPDATE_ORDER_DATES,
        (requested_completion_date, expected_completion_date, order_project_id),
    )


_UPDATE_ORDER_SNAPSHOT = (
    "UPDATE project_order SET acceptance_date = %s, lead_time_days = %s, "
    "expected_completion_date = %s, product_dependencies = %s, "
    "updated_at = now() WHERE id = %s"
)


def update_order_snapshot(
    conn: Executor,
    *,
    order_project_id: str,
    acceptance_date: datetime | None,
    lead_time_days: int | None,
    expected_completion_date: datetime | None,
    product_dependencies: list[dict[str, Any]] | None,
) -> None:
    """Write the order snapshot captured at project ensure / lazy backfill
    (add-four-date-model, D9): ``acceptance_date`` from the order creation
    date, ``lead_time_days`` the snapshotted resolved lead time,
    ``expected_completion_date`` the committed date and
    ``product_dependencies`` the opaque jsonb edge snapshot. ``None`` values
    are written as NULL (nullable columns, no DEFAULT)."""
    dependencies = (
        json.dumps(product_dependencies) if product_dependencies is not None else None
    )
    conn.execute(
        _UPDATE_ORDER_SNAPSHOT,
        (
            acceptance_date,
            lead_time_days,
            expected_completion_date,
            dependencies,
            order_project_id,
        ),
    )


_INSERT_ORDER_ITEM = (
    "INSERT INTO project_order_item (id, order_project_id, order_item_id, state, "
    "jeopardy) VALUES (%s, %s, %s, %s, %s)"
)
_SELECT_ORDER_ITEM_BY_KEY = (
    _SELECT_ORDER_ITEM + " WHERE order_project_id = %s AND order_item_id = %s"
)


def find_or_create_order_item(
    conn: Executor,
    *,
    order_project_id: str,
    order_item_id: str,
    state: str,
) -> tuple[dict[str, Any], bool]:
    """One projection row per order item (D4 — ``state`` mirrors the order
    state at creation; :func:`update_order_item_states` keeps them in step).
    A concurrent create raises ``UniqueViolation`` → transaction boundary."""
    existing = _rows_of(
        conn.execute(_SELECT_ORDER_ITEM_BY_KEY, (order_project_id, order_item_id))
    )
    if existing:
        return _row_to_dict(_ORDER_ITEM_COLUMNS, existing[0]), False
    conn.execute(
        _INSERT_ORDER_ITEM,
        (str(uuid.uuid4()), order_project_id, order_item_id, state, False),
    )
    rows = _rows_of(
        conn.execute(_SELECT_ORDER_ITEM_BY_KEY, (order_project_id, order_item_id))
    )
    return _row_to_dict(_ORDER_ITEM_COLUMNS, rows[0]), True


def get_order_item(
    conn: Executor, *, order_project_id: str, order_item_id: str
) -> dict[str, Any] | None:
    rows = _rows_of(
        conn.execute(_SELECT_ORDER_ITEM_BY_KEY, (order_project_id, order_item_id))
    )
    if not rows:
        return None
    return _row_to_dict(_ORDER_ITEM_COLUMNS, rows[0])


def get_order_items(conn: Executor, order_project_id: str) -> list[dict[str, Any]]:
    rows = _rows_of(
        conn.execute(
            _SELECT_ORDER_ITEM + " WHERE order_project_id = %s", (order_project_id,)
        )
    )
    return [_row_to_dict(_ORDER_ITEM_COLUMNS, row) for row in rows]


def get_orders_by_row_ids(
    conn: Executor, order_project_ids: Sequence[str]
) -> dict[str, dict[str, Any]]:
    """The order rows for a set of ``project_order.id`` keys, one query.

    The batched read for collection handlers (milestones) that need each row's
    order snapshot: one ``ANY(%s)`` read instead of two per row. An empty
    input issues no query."""
    if not order_project_ids:
        return {}
    rows = _rows_of(
        conn.execute(_SELECT_ORDER + " WHERE id = ANY(%s)", (list(order_project_ids),))
    )
    return {str(row[0]): _order_from_row(row) for row in rows}


def get_order_items_for_orders(
    conn: Executor, order_project_ids: Sequence[str]
) -> dict[str, list[dict[str, Any]]]:
    """The order items of a set of ``project_order.id`` keys, grouped by row
    id, in one query (the batched milestone read). An empty input issues no
    query."""
    if not order_project_ids:
        return {}
    rows = _rows_of(
        conn.execute(
            _SELECT_ORDER_ITEM + " WHERE order_project_id = ANY(%s)",
            (list(order_project_ids),),
        )
    )
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        item = _row_to_dict(_ORDER_ITEM_COLUMNS, row)
        grouped.setdefault(str(item["order_project_id"]), []).append(item)
    return grouped


_UPDATE_ORDER_ITEM_STATES = (
    "UPDATE project_order_item SET state = %s, updated_at = now() "
    "WHERE order_project_id = %s"
)


def update_order_item_states(
    conn: Executor, *, order_project_id: str, state: str
) -> None:
    """Mirror the order state onto its item rows (D4 — in the same
    transaction as the order state change)."""
    conn.execute(_UPDATE_ORDER_ITEM_STATES, (state, order_project_id))


def item_states_for_order(conn: Executor, order_project_id: str) -> list[str]:
    rows = _rows_of(
        conn.execute(
            "SELECT state FROM project_order_item WHERE order_project_id = %s",
            (order_project_id,),
        )
    )
    return [str(row[0]) for row in rows]


def item_states_for_site(conn: Executor, site_id: str) -> list[str]:
    """The item states of every order covering the site (the per-site roll-up
    input — two parameterized reads, no join)."""
    states: list[str] = []
    for order_project_id in order_ids_for_site(conn, site_id):
        states.extend(item_states_for_order(conn, order_project_id))
    return states


_SET_ORDER_ITEM_JEOPARDY = (
    "UPDATE project_order_item SET jeopardy = %s, jeopardy_reason = %s, "
    "updated_at = now() WHERE order_project_id = %s AND order_item_id = %s"
)


def set_order_item_jeopardy(
    conn: Executor,
    *,
    order_project_id: str,
    order_item_id: str,
    jeopardy: bool,
    reason: str | None,
) -> bool:
    """Flag/clear one order item's jeopardy (the forward seam, D5). Returns
    False when the order item is unknown (the caller acks permanently)."""
    result = conn.execute(
        _SET_ORDER_ITEM_JEOPARDY,
        (jeopardy, reason, order_project_id, order_item_id),
    )
    if _rowcount_of(result) > 0:
        return True
    # The fake reports no rowcount: fall back to an existence check.
    return (
        get_order_item(
            conn, order_project_id=order_project_id, order_item_id=order_item_id
        )
        is not None
    )


_UPDATE_ORDER_ITEM_FOUR_DATES = (
    "UPDATE project_order_item SET requested_date = %s, committed_date = %s, "
    "computed_forecast_date = %s, actual_date = %s, sla_basis_date = %s, "
    "sla_basis_source = %s, derived_status = %s, updated_at = now() "
    "WHERE id = %s"
)


def update_order_item_four_dates(
    conn: Executor,
    *,
    item_id: str,
    requested_date: datetime | None,
    committed_date: datetime | None,
    computed_forecast_date: datetime | None,
    actual_date: datetime | None,
    sla_basis_date: datetime | None,
    sla_basis_source: str | None,
    derived_status: str | None,
) -> None:
    """Write one site-service row's derived date/status column set
    (add-four-date-model, design › D9; ``item_id`` is the
    ``project_order_item.id`` primary key — the site service id). The caller
    diffs the computed values against the stored row and calls this only when
    a value changed; every value is a bound parameter."""
    conn.execute(
        _UPDATE_ORDER_ITEM_FOUR_DATES,
        (
            requested_date,
            committed_date,
            computed_forecast_date,
            actual_date,
            sla_basis_date,
            sla_basis_source,
            derived_status,
            item_id,
        ),
    )


_UPDATE_ORDER_ITEM_FORECAST_OVERRIDE = (
    "UPDATE project_order_item SET forecast_override_date = %s, "
    "forecast_override_reason = %s, forecast_override_actor = %s, "
    "forecast_override_at = %s, updated_at = now() WHERE id = %s"
)


def update_order_item_forecast_override(
    conn: Executor,
    *,
    item_id: str,
    forecast_override_date: datetime | None,
    forecast_override_reason: str | None,
    forecast_override_actor: str | None,
    forecast_override_at: datetime | None,
) -> None:
    """Set (or clear — all four values ``None``) a site service's PM forecast
    override columns (0126; ``item_id`` is the ``project_order_item.id``
    primary key). The stored ``computed_forecast_date`` is never touched
    here."""
    conn.execute(
        _UPDATE_ORDER_ITEM_FORECAST_OVERRIDE,
        (
            forecast_override_date,
            forecast_override_reason,
            forecast_override_actor,
            forecast_override_at,
            item_id,
        ),
    )


# --------------------------------------------------------------------------
# project_milestone
# --------------------------------------------------------------------------


_SELECT_MILESTONE_BY_ORDER = _SELECT_MILESTONE + " WHERE order_project_id = %s"
_INSERT_MILESTONE = (
    "INSERT INTO project_milestone "
    "(id, customer_project_id, order_project_id, name, due_date, requested_date, "
    "state, jeopardy) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
)


def find_or_create_milestone(
    conn: Executor,
    *,
    project_id: str,
    order_project_id: str,
    name: str,
    due_date: datetime,
) -> tuple[dict[str, Any], bool]:
    """The D7 milestone (one per order, unique ``order_project_id``;
    ``due_date`` = the order's requested completion date). A concurrent
    create raises ``UniqueViolation`` → transaction boundary."""
    existing = _rows_of(conn.execute(_SELECT_MILESTONE_BY_ORDER, (order_project_id,)))
    if existing:
        return _row_to_dict(_MILESTONE_COLUMNS, existing[0]), False
    conn.execute(
        _INSERT_MILESTONE,
        (
            str(uuid.uuid4()),
            project_id,
            order_project_id,
            name,
            due_date,
            due_date,
            "pending",
            False,
        ),
    )
    rows = _rows_of(conn.execute(_SELECT_MILESTONE_BY_ORDER, (order_project_id,)))
    return _row_to_dict(_MILESTONE_COLUMNS, rows[0]), True


def get_milestone_by_order(
    conn: Executor, order_project_id: str
) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_MILESTONE_BY_ORDER, (order_project_id,)))
    if not rows:
        return None
    return _row_to_dict(_MILESTONE_COLUMNS, rows[0])


def get_milestone_by_id(conn: Executor, milestone_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_MILESTONE + " WHERE id = %s", (milestone_id,)))
    if not rows:
        return None
    return _row_to_dict(_MILESTONE_COLUMNS, rows[0])


_UPDATE_MILESTONE_ACHIEVED = (
    "UPDATE project_milestone SET state = 'achieved', achieved_at = %s, "
    "actual_date = %s, updated_at = now() WHERE id = %s AND state = 'pending'"
)


def update_milestone_achieved(
    conn: Executor, *, milestone_id: str, achieved_at: datetime
) -> bool:
    """Achieve a pending milestone (guarded — an achieved milestone is never
    re-achieved; returns False when the guard matched no row). ``achieved_at``
    stays the actual-date alias: ``actual_date`` is written in lockstep."""
    result = conn.execute(
        _UPDATE_MILESTONE_ACHIEVED, (achieved_at, achieved_at, milestone_id)
    )
    if _rowcount_of(result) > 0:
        return True
    row = get_milestone_by_id(conn, milestone_id)
    return row is not None and row["state"] == "achieved"


_UPDATE_MILESTONE_DUE = (
    "UPDATE project_milestone SET due_date = %s, requested_date = %s, "
    "updated_at = now() WHERE id = %s"
)


def update_milestone_due_date(
    conn: Executor, *, milestone_id: str, due_date: datetime
) -> bool:
    """Sync the milestone's due date to the order's current requested
    completion date (add-entity-audit-trail, design › Workflows 7 — a revision
    that moves the completion date). ``due_date`` stays the requested-date
    alias: ``requested_date`` is written in lockstep. Returns False when no row
    matched."""
    result = conn.execute(_UPDATE_MILESTONE_DUE, (due_date, due_date, milestone_id))
    return _rowcount_of(result) > 0


_UPDATE_MILESTONE_JEOPARDY = (
    "UPDATE project_milestone SET jeopardy = %s, jeopardy_reason = %s, "
    "updated_at = now() WHERE id = %s"
)


def update_milestone_jeopardy(
    conn: Executor, *, milestone_id: str, jeopardy: bool, reason: str | None
) -> None:
    conn.execute(_UPDATE_MILESTONE_JEOPARDY, (jeopardy, reason, milestone_id))


_UPDATE_MILESTONE_FOUR_DATES = (
    "UPDATE project_milestone SET due_date = %s, requested_date = %s, "
    "committed_date = %s, computed_forecast_date = %s, actual_date = %s, "
    "achieved_at = %s, sla_basis_date = %s, sla_basis_source = %s, "
    "derived_status = %s, updated_at = now() WHERE id = %s"
)


def update_milestone_four_dates(
    conn: Executor,
    *,
    milestone_id: str,
    requested_date: datetime | None,
    committed_date: datetime | None,
    computed_forecast_date: datetime | None,
    actual_date: datetime | None,
    sla_basis_date: datetime | None,
    sla_basis_source: str | None,
    derived_status: str | None,
) -> None:
    """Write one milestone's derived date/status column set (add-four-date-model,
    design › D9). The milestone keeps its aliases in lockstep: ``due_date`` is
    written with ``requested_date`` and ``achieved_at`` with ``actual_date``.
    The caller diffs the computed values against the stored row and calls this
    only when a value changed; every value is a bound parameter."""
    conn.execute(
        _UPDATE_MILESTONE_FOUR_DATES,
        (
            requested_date,
            requested_date,
            committed_date,
            computed_forecast_date,
            actual_date,
            actual_date,
            sla_basis_date,
            sla_basis_source,
            derived_status,
            milestone_id,
        ),
    )


_UPDATE_MILESTONE_FORECAST_OVERRIDE = (
    "UPDATE project_milestone SET forecast_override_date = %s, "
    "forecast_override_reason = %s, forecast_override_actor = %s, "
    "forecast_override_at = %s, updated_at = now() WHERE id = %s"
)


def update_milestone_forecast_override(
    conn: Executor,
    *,
    milestone_id: str,
    forecast_override_date: datetime | None,
    forecast_override_reason: str | None,
    forecast_override_actor: str | None,
    forecast_override_at: datetime | None,
) -> None:
    """Set (or clear — all four values ``None``) a milestone's PM forecast
    override columns (0131). The stored ``computed_forecast_date`` is never
    touched here."""
    conn.execute(
        _UPDATE_MILESTONE_FORECAST_OVERRIDE,
        (
            forecast_override_date,
            forecast_override_reason,
            forecast_override_actor,
            forecast_override_at,
            milestone_id,
        ),
    )


def list_milestones(
    conn: Executor,
    *,
    offset: int = 0,
    limit: int = 50,
    customer_project_id: str | None = None,
    state: str | None = None,
    jeopardy: bool | None = None,
    derived_status: str | None = None,
    project_ids: Sequence[str] | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """The milestone collection. ``derived_status`` is the closed-enum filter
    (``PROJECT_DERIVED_STATUSES``) and is always a bound parameter; an unknown
    value is refused before any SQL runs (threat-model T-7)."""
    where: list[str] = []
    params: list[Any] = []
    if customer_project_id is not None:
        where.append("customer_project_id = %s")
        params.append(customer_project_id)
    if state is not None:
        where.append("state = %s")
        params.append(state)
    if jeopardy is not None:
        where.append("jeopardy = %s")
        params.append(jeopardy)
    if derived_status is not None:
        if derived_status not in PROJECT_DERIVED_STATUSES:
            raise ValueError(
                f"unsupported derived_status filter {derived_status!r} "
                "(expected one of PROJECT_DERIVED_STATUSES)"
            )
        where.append("derived_status = %s")
        params.append(derived_status)
    if project_ids is not None:
        where.append("customer_project_id = ANY(%s)")
        params.append(list(project_ids))
    total, rows = _paged_query(
        conn,
        table="project_milestone",
        columns=_MILESTONE_COLUMNS,
        where=where,
        params=params,
        order_by=("due_date",),
        offset=offset,
        limit=limit,
    )
    return total, rows


# --------------------------------------------------------------------------
# project_ra_item / project_task (the PM-managed resources)
# --------------------------------------------------------------------------


#: The INSERT column list is the row-projection tuple minus its two trailing
#: server-side timestamp columns (``created_at`` / ``updated_at``, filled by the
#: DDL default) — the existing tuple stays the single source (§E.1(e)).
_INSERT_RA_ITEM = insert_into("project_ra_item", _RA_ITEM_COLUMNS[:-2])
_INSERT_TASK = insert_into("project_task", _TASK_COLUMNS[:-2])


def insert_ra_item(
    conn: Executor,
    *,
    item_id: str,
    project_id: str,
    site_id: str | None,
    ra_type: str,
    title: str,
    description: str | None,
    owner: str,
    status: str,
    due_date: datetime | None,
    transitions: str,
    created_by: str,
) -> dict[str, Any]:
    conn.execute(
        _INSERT_RA_ITEM,
        (
            item_id,
            project_id,
            site_id,
            ra_type,
            title,
            description,
            owner,
            status,
            due_date,
            transitions,
            created_by,
        ),
    )
    rows = _rows_of(conn.execute(_SELECT_RA_ITEM + " WHERE id = %s", (item_id,)))
    return _row_to_dict(_RA_ITEM_COLUMNS, rows[0])


def insert_task(
    conn: Executor,
    *,
    item_id: str,
    project_id: str,
    site_id: str | None,
    title: str,
    description: str | None,
    owner: str | None,
    status: str,
    due_date: datetime | None,
    transitions: str,
    created_by: str,
) -> dict[str, Any]:
    conn.execute(
        _INSERT_TASK,
        (
            item_id,
            project_id,
            site_id,
            title,
            description,
            owner,
            status,
            due_date,
            transitions,
            created_by,
        ),
    )
    rows = _rows_of(conn.execute(_SELECT_TASK + " WHERE id = %s", (item_id,)))
    return _row_to_dict(_TASK_COLUMNS, rows[0])


def get_ra_item_by_id(conn: Executor, item_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_RA_ITEM + " WHERE id = %s", (item_id,)))
    if not rows:
        return None
    return _row_to_dict(_RA_ITEM_COLUMNS, rows[0])


def get_task_by_id(conn: Executor, item_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_TASK + " WHERE id = %s", (item_id,)))
    if not rows:
        return None
    return _row_to_dict(_TASK_COLUMNS, rows[0])


_RA_UPDATE_FIELDS = (
    "UPDATE project_ra_item SET title = %s, description = %s, owner = %s, "
    "due_date = %s, updated_at = now() WHERE id = %s"
)
_TASK_UPDATE_FIELDS = (
    "UPDATE project_task SET title = %s, description = %s, owner = %s, "
    "due_date = %s, updated_at = now() WHERE id = %s"
)


def update_ra_item(
    conn: Executor,
    *,
    item_id: str,
    title: str,
    description: str | None,
    owner: str,
    due_date: datetime | None,
) -> dict[str, Any]:
    conn.execute(_RA_UPDATE_FIELDS, (title, description, owner, due_date, item_id))
    rows = _rows_of(conn.execute(_SELECT_RA_ITEM + " WHERE id = %s", (item_id,)))
    return _row_to_dict(_RA_ITEM_COLUMNS, rows[0])


def update_task(
    conn: Executor,
    *,
    item_id: str,
    title: str,
    description: str | None,
    owner: str | None,
    due_date: datetime | None,
) -> dict[str, Any]:
    conn.execute(_TASK_UPDATE_FIELDS, (title, description, owner, due_date, item_id))
    rows = _rows_of(conn.execute(_SELECT_TASK + " WHERE id = %s", (item_id,)))
    return _row_to_dict(_TASK_COLUMNS, rows[0])


_RA_GUARDED_STATUS = (
    "UPDATE project_ra_item SET status = %s, transitions = %s, "
    "updated_at = now() WHERE id = %s AND status = %s"
)
_TASK_GUARDED_STATUS = (
    "UPDATE project_task SET status = %s, transitions = %s, "
    "updated_at = now() WHERE id = %s AND status = %s"
)


def guarded_status_update(
    conn: Executor,
    *,
    table: str,
    item_id: str,
    from_status: str,
    to_status: str,
    transitions_json: str,
) -> bool:
    """The guarded status transition (T10): ``UPDATE … WHERE id = %s AND
    status = %s`` — a concurrent patch that moved the status first matches no
    row (the caller re-validates against the reloaded row). ``transitions``
    is the append-only jsonb log written whole (the caller appends the
    server-side entry; D9)."""
    if table == "project_ra_item":
        sql = _RA_GUARDED_STATUS
    elif table == "project_task":
        sql = _TASK_GUARDED_STATUS
    else:  # pragma: no cover — the callers pin the table
        raise ValueError(f"unsupported transitions table: {table!r}")
    result = conn.execute(sql, (to_status, transitions_json, item_id, from_status))
    if _rowcount_of(result) > 0:
        return True
    # The fake reports no rowcount: fall back to a state check — the update
    # applied iff the row now carries the target status.
    if table == "project_ra_item":
        row = get_ra_item_by_id(conn, item_id)
    else:
        row = get_task_by_id(conn, item_id)
    return row is not None and row["status"] == to_status


def list_ra_items(
    conn: Executor,
    *,
    offset: int = 0,
    limit: int = 50,
    customer_project_id: str | None = None,
    ra_type: str | None = None,
    status: str | None = None,
    site_id: str | None = None,
    project_ids: Sequence[str] | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    where: list[str] = []
    params: list[Any] = []
    if customer_project_id is not None:
        where.append("customer_project_id = %s")
        params.append(customer_project_id)
    if ra_type is not None:
        where.append("ra_type = %s")
        params.append(ra_type)
    if status is not None:
        where.append("status = %s")
        params.append(status)
    if site_id is not None:
        where.append("site_id = %s")
        params.append(site_id)
    if project_ids is not None:
        where.append("customer_project_id = ANY(%s)")
        params.append(list(project_ids))
    total, rows = _paged_query(
        conn,
        table="project_ra_item",
        columns=_RA_ITEM_COLUMNS,
        where=where,
        params=params,
        order_by=("created_at",),
        offset=offset,
        limit=limit,
    )
    return total, rows


def list_tasks(
    conn: Executor,
    *,
    offset: int = 0,
    limit: int = 50,
    customer_project_id: str | None = None,
    status: str | None = None,
    site_id: str | None = None,
    owner: str | None = None,
    project_ids: Sequence[str] | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    where: list[str] = []
    params: list[Any] = []
    if customer_project_id is not None:
        where.append("customer_project_id = %s")
        params.append(customer_project_id)
    if status is not None:
        where.append("status = %s")
        params.append(status)
    if site_id is not None:
        where.append("site_id = %s")
        params.append(site_id)
    if owner is not None:
        where.append("owner = %s")
        params.append(owner)
    if project_ids is not None:
        where.append("customer_project_id = ANY(%s)")
        params.append(list(project_ids))
    total, rows = _paged_query(
        conn,
        table="project_task",
        columns=_TASK_COLUMNS,
        where=where,
        params=params,
        order_by=("created_at",),
        offset=offset,
        limit=limit,
    )
    return total, rows


# --------------------------------------------------------------------------
# project_appointment (add-project-reporting-and-appointments — design §2,
# D1/D3; task 2.2)
# --------------------------------------------------------------------------

#: The non-terminal TMF646 statuses. The upcoming-appointment query excludes
#: the terminal states (``completed``/``failed``/``cancelled``) through this
#: whitelist — equivalent to ``NOT IN`` under the table's CHECK enum and
#: parameter-bound (no interpolated SQL).
_NON_TERMINAL_APPOINTMENT_STATUSES = ("initialized", "confirmed")

#: The transition timestamp column per target status — a **server-side**
#: allow-list keyed on the validated target status; the column name is never
#: derived from caller input (the SQL text stays static per branch).
_TRANSITION_TIMESTAMP_COLUMNS = {
    "confirmed": "confirmed_at",
    "completed": "completed_at",
    "failed": "failed_at",
    "cancelled": "cancelled_at",
}

_APPOINTMENT_COLUMNS = (
    "id",
    "customer_project_id",
    "site_id",
    "category",
    "description",
    "status",
    "valid_for_start",
    "valid_for_end",
    "related_party",
    "related_place",
    "related_entity",
    "transitions",
    "confirmed_at",
    "completed_at",
    "failed_at",
    "cancelled_at",
    "created_by",
    "created_at",
    "updated_at",
    # add-appointment-flowback (design › Data model › 2; D6): the additive
    # source-attribution columns (typed — the ingestion path matches on the
    # pair; native rows carry ('native', NULL, NULL)).
    "source",
    "source_system_id",
    "source_external_ref",
)
_SELECT_APPOINTMENT = (
    "SELECT id, customer_project_id, site_id, category, description, status, "
    "valid_for_start, valid_for_end, related_party, related_place, "
    "related_entity, transitions, confirmed_at, completed_at, failed_at, "
    "cancelled_at, created_by, created_at, updated_at, source, "
    "source_system_id, source_external_ref FROM project_appointment"
)

#: ``source`` is written explicitly as ``'native'`` (the b6fba9f2 precedent —
#: DSQL has no DEFAULT on ADD COLUMN, 0115, so the column is nullable and the
#: idempotent backfill 0122 only covers rows that existed at migration time;
#: every new row must carry its own value).
_INSERT_APPOINTMENT = (
    "INSERT INTO project_appointment "
    "(id, customer_project_id, site_id, category, description, status, "
    "valid_for_start, valid_for_end, related_party, related_place, "
    "related_entity, transitions, created_by, source) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'native')"
)


def insert_appointment(
    conn: Executor,
    *,
    appointment_id: str,
    project_id: str,
    site_id: str | None,
    category: str | None,
    description: str | None,
    valid_for_start: datetime,
    valid_for_end: datetime,
    related_party: list[Any],
    related_place: dict[str, Any],
    related_entity: list[Any],
    transitions: list[Any],
    created_by: str,
) -> dict[str, Any]:
    """Insert a booked appointment with ``status`` pinned to ``initialized``
    (D3 — the status is **never** taken from client input, R3). The TMF646
    opaque parts ride as jsonb (serialized here; never filtered on)."""
    conn.execute(
        _INSERT_APPOINTMENT,
        (
            appointment_id,
            project_id,
            site_id,
            category,
            description,
            "initialized",
            valid_for_start,
            valid_for_end,
            json.dumps(related_party),
            json.dumps(related_place),
            json.dumps(related_entity),
            json.dumps(transitions),
            created_by,
        ),
    )
    rows = _rows_of(
        conn.execute(_SELECT_APPOINTMENT + " WHERE id = %s", (appointment_id,))
    )
    return _row_to_dict(_APPOINTMENT_COLUMNS, rows[0])


def get_appointment_by_id(conn: Executor, appointment_id: str) -> dict[str, Any] | None:
    rows = _rows_of(
        conn.execute(_SELECT_APPOINTMENT + " WHERE id = %s", (appointment_id,))
    )
    if not rows:
        return None
    return _row_to_dict(_APPOINTMENT_COLUMNS, rows[0])


_PATCH_APPOINTMENT = (
    "UPDATE project_appointment SET category = %s, description = %s, "
    "valid_for_start = %s, valid_for_end = %s, related_party = %s, "
    "related_place = %s, related_entity = %s, updated_at = now() "
    "WHERE id = %s AND status = %s"
)


def patch_appointment(
    conn: Executor,
    *,
    appointment_id: str,
    from_status: str,
    category: str | None,
    description: str | None,
    valid_for_start: datetime,
    valid_for_end: datetime,
    related_party: list[Any],
    related_place: dict[str, Any],
    related_entity: list[Any],
) -> bool:
    """The guarded field/reschedule patch (ADR-0018 — the caller validates
    the state machine **inside the same transaction**, so a whole-tx OCC
    retry re-validates against the committed state). The ``AND status = %s``
    guard: a concurrent transition that moved the status first matches no row
    and the caller re-validates (the #6 T10 pattern). A reschedule records no
    transition (design §4 — the ``transitions`` log is untouched here)."""
    result = conn.execute(
        _PATCH_APPOINTMENT,
        (
            category,
            description,
            valid_for_start,
            valid_for_end,
            json.dumps(related_party),
            json.dumps(related_place),
            json.dumps(related_entity),
            appointment_id,
            from_status,
        ),
    )
    if _rowcount_of(result) > 0:
        return True
    # The fake may report no rowcount: fall back to a state check — the patch
    # applied iff the row still carries the guarded status.
    row = get_appointment_by_id(conn, appointment_id)
    return row is not None and row["status"] == from_status


_TRANSITION_APPOINTMENT_SQL = {
    "confirmed": (
        "UPDATE project_appointment SET status = %s, transitions = %s, "
        "confirmed_at = %s, updated_at = now() WHERE id = %s AND status = %s"
    ),
    "completed": (
        "UPDATE project_appointment SET status = %s, transitions = %s, "
        "completed_at = %s, updated_at = now() WHERE id = %s AND status = %s"
    ),
    "failed": (
        "UPDATE project_appointment SET status = %s, transitions = %s, "
        "failed_at = %s, updated_at = now() WHERE id = %s AND status = %s"
    ),
    "cancelled": (
        "UPDATE project_appointment SET status = %s, transitions = %s, "
        "cancelled_at = %s, updated_at = now() WHERE id = %s AND status = %s"
    ),
}


def transition_appointment(
    conn: Executor,
    *,
    appointment_id: str,
    from_status: str,
    to_status: str,
    transitions: list[Any],
    transitioned_at: datetime,
) -> bool:
    """The guarded lifecycle transition (D3): sets ``status``, appends the
    server-side entry to the append-only ``transitions`` log (written whole —
    the caller appends) and sets the target status's timestamp column (the
    column comes from the server-side allow-list keyed on ``to_status``,
    never from caller input). Guarded by ``AND status = %s`` (``from_status``):
    a concurrent transition that moved the status first matches no row and the
    caller re-validates (design §2 OCC table)."""
    sql = _TRANSITION_TIMESTAMP_COLUMNS.get(to_status)
    if sql is None:
        raise ValueError(f"no transition timestamp column for status {to_status!r}")
    result = conn.execute(
        _TRANSITION_APPOINTMENT_SQL[to_status],
        (
            to_status,
            json.dumps(transitions),
            transitioned_at,
            appointment_id,
            from_status,
        ),
    )
    if _rowcount_of(result) > 0:
        return True
    # The fake may report no rowcount: fall back to a state check — the
    # transition applied iff the row now carries the target status.
    row = get_appointment_by_id(conn, appointment_id)
    return row is not None and row["status"] == to_status


# --------------------------------------------------------------------------
# Flowback ingestion (add-appointment-flowback, design › Data model › 2; D6)
# --------------------------------------------------------------------------

_INSERT_FLOWBACK_APPOINTMENT = (
    "INSERT INTO project_appointment "
    "(id, customer_project_id, site_id, category, description, status, "
    "valid_for_start, valid_for_end, related_party, related_place, "
    "related_entity, transitions, created_by, source, source_system_id, "
    "source_external_ref) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)


def insert_flowback_appointment(
    conn: Executor,
    *,
    appointment_id: str,
    project_id: str,
    site_id: str | None,
    category: str | None,
    description: str | None,
    status: str,
    valid_for_start: datetime,
    valid_for_end: datetime,
    related_party: list[Any],
    related_place: dict[str, Any],
    related_entity: list[Any],
    transitions: list[Any],
    created_by: str,
    source_system_id: str,
    source_external_ref: str,
) -> dict[str, Any]:
    """Insert an externally sourced appointment (the flowback ingestion path).

    Unlike :func:`insert_appointment` the status is **not** pinned to
    ``initialized`` — the flowback policy decides the initial state
    (``initialized`` by default; ``confirmed`` when signalled — D7's create
    rule). The source attribution rides the additive columns (D6);
    ``created_by`` carries the ``'system:' || source_system_id`` marker (the
    consumer path is system-initiated, D11)."""
    conn.execute(
        _INSERT_FLOWBACK_APPOINTMENT,
        (
            appointment_id,
            project_id,
            site_id,
            category,
            description,
            status,
            valid_for_start,
            valid_for_end,
            json.dumps(related_party),
            json.dumps(related_place),
            json.dumps(related_entity),
            json.dumps(transitions),
            created_by,
            "external",
            source_system_id,
            source_external_ref,
        ),
    )
    rows = _rows_of(
        conn.execute(_SELECT_APPOINTMENT + " WHERE id = %s", (appointment_id,))
    )
    return _row_to_dict(_APPOINTMENT_COLUMNS, rows[0])


_SELECT_APPOINTMENT_BY_SOURCE = (
    _SELECT_APPOINTMENT + " WHERE source_system_id = %s AND source_external_ref = %s"
)


def find_appointment_by_source(
    conn: Executor, *, source_system_id: str, source_external_ref: str
) -> dict[str, Any] | None:
    """The in-transaction match (D6 — the primary duplication guard): the
    external appointment for the (system id, external reference) pair. The
    unique index (0118) is the backstop, not the mechanism (async-build lag)."""
    rows = _rows_of(
        conn.execute(
            _SELECT_APPOINTMENT_BY_SOURCE, (source_system_id, source_external_ref)
        )
    )
    if not rows:
        return None
    return _row_to_dict(_APPOINTMENT_COLUMNS, rows[0])


_INSERT_FLOWBACK_REJECTION = (
    "INSERT INTO project_flowback_rejection "
    "(source_system_id, source_external_ref, customer_project_id, event_id, "
    "reason_code, reason_message, correlation_id) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s)"
)


def insert_flowback_rejection(
    conn: Executor,
    *,
    source_system_id: str,
    source_external_ref: str | None,
    customer_project_id: str | None,
    event_id: str,
    reason_code: str,
    reason_message: str,
    correlation_id: str,
) -> None:
    """Append one rejected-flowback audit row (D10) — in the **same
    transaction** as the (non-)change (the ADR-0021 pattern). The TMF-
    ``Error``-shaped outcome: non-empty ``reason_code`` + ``reason_message``
    (``error_code`` keeps the delivered '400' default). The unique
    ``event_id`` index (0120) is the second dedupe layer — a redrive past the
    claim TTL collides here and the caller treats it as the duplicate ack."""
    conn.execute(
        _INSERT_FLOWBACK_REJECTION,
        (
            source_system_id,
            source_external_ref,
            customer_project_id,
            event_id,
            reason_code,
            reason_message,
            correlation_id,
        ),
    )


def upcoming_appointments(
    conn: Executor,
    *,
    customer_project_id: str,
    now: datetime,
    site_id: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """The upcoming-appointment query (design §2): appointments whose window
    has not ended, **excluding terminal states**, sorted on ``valid_for_start``
    (the typed sort column, 0025). Used by the report snapshot (D5)."""
    where: list[str] = ["customer_project_id = %s", "status = ANY(%s)"]
    params: list[Any] = [customer_project_id, list(_NON_TERMINAL_APPOINTMENT_STATUSES)]
    if site_id is not None:
        where.append("site_id = %s")
        params.append(site_id)
    where.append("valid_for_end >= %s")
    params.append(now)
    # ``select_from`` carries the validated WHERE fragments and ORDER BY term;
    # the LIMIT-only tail stays a fixed literal (``limit_offset=True`` emits
    # LIMIT+OFFSET — this query has no OFFSET; the bound value is the only input).
    sql = (
        select_from(
            _APPOINTMENT_COLUMNS,
            "project_appointment",
            where=where,
            order_by=("valid_for_start",),
        )
        + " LIMIT %s"
    )
    rows = _rows_of(conn.execute(sql, (*params, limit)))
    return [_row_to_dict(_APPOINTMENT_COLUMNS, row) for row in rows]


def list_appointments(
    conn: Executor,
    *,
    offset: int = 0,
    limit: int = 50,
    customer_project_id: str | None = None,
    site_id: str | None = None,
    status: str | None = None,
    project_ids: Sequence[str] | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """The appointment collection. ``project_ids`` = the PM's assigned
    project ids (the sub-resource row-filter — ``customer_project_id =
    ANY(%s)``; reads.py resolves the PM's assigned customers to project ids,
    the #6 ``list_sites``/``list_milestones`` pattern — the tables carry the
    typed ``customer_project_id`` scoping key, not the customer key)."""
    where: list[str] = []
    params: list[Any] = []
    if customer_project_id is not None:
        where.append("customer_project_id = %s")
        params.append(customer_project_id)
    if site_id is not None:
        where.append("site_id = %s")
        params.append(site_id)
    if status is not None:
        where.append("status = %s")
        params.append(status)
    if project_ids is not None:
        where.append("customer_project_id = ANY(%s)")
        params.append(list(project_ids))
    total, rows = _paged_query(
        conn,
        table="project_appointment",
        columns=_APPOINTMENT_COLUMNS,
        where=where,
        params=params,
        order_by=("valid_for_start",),
        offset=offset,
        limit=limit,
    )
    return total, rows


# --------------------------------------------------------------------------
# project_status_report (design §2, D5 — insert-only; task 2.2)
# --------------------------------------------------------------------------


_REPORT_COLUMNS = (
    "id",
    "customer_project_id",
    "generated_at",
    "snapshot",
    "export_key",
    "created_by",
    "created_at",
)
_SELECT_REPORT = (
    "SELECT id, customer_project_id, generated_at, snapshot, export_key, "
    "created_by, created_at FROM project_status_report"
)

_INSERT_REPORT = (
    "INSERT INTO project_status_report "
    "(id, customer_project_id, generated_at, snapshot, created_by) "
    "VALUES (%s, %s, %s, %s, %s)"
)


def insert_status_report(
    conn: Executor,
    *,
    report_id: str,
    project_id: str,
    generated_at: datetime,
    snapshot: dict[str, Any],
    created_by: str,
) -> dict[str, Any]:
    """Insert-only generation (D5): every generation is a **new** immutable
    instance — an old instance is never mutated. ``export_key`` stays NULL
    until the first export (the only later write path)."""
    conn.execute(
        _INSERT_REPORT,
        (report_id, project_id, generated_at, json.dumps(snapshot), created_by),
    )
    rows = _rows_of(conn.execute(_SELECT_REPORT + " WHERE id = %s", (report_id,)))
    return _row_to_dict(_REPORT_COLUMNS, rows[0])


def get_status_report_by_id(conn: Executor, report_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_REPORT + " WHERE id = %s", (report_id,)))
    if not rows:
        return None
    return _row_to_dict(_REPORT_COLUMNS, rows[0])


_SET_REPORT_EXPORT_KEY = (
    "UPDATE project_status_report SET export_key = %s "
    "WHERE id = %s AND (export_key IS NULL OR export_key = %s)"
)


def set_report_export_key(conn: Executor, *, report_id: str, export_key: str) -> bool:
    """The conditional export-key set (design §2 OCC table): **effect-free by
    construction** — the first export sets the key, a re-export with the same
    server-generated key matches (idempotent, same key), a different key never
    overwrites, and an unknown id matches no row. No OCC conflict: the WHERE
    makes the write commutative."""
    result = conn.execute(_SET_REPORT_EXPORT_KEY, (export_key, report_id, export_key))
    if _rowcount_of(result) > 0:
        return True
    # The fake may report no rowcount: fall back to a state check — the set
    # applied iff the row now carries this key.
    row = get_status_report_by_id(conn, report_id)
    return row is not None and row["export_key"] == export_key


def list_status_reports(
    conn: Executor,
    *,
    offset: int = 0,
    limit: int = 50,
    customer_project_id: str | None = None,
    project_ids: Sequence[str] | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """The status-report collection, **newest first** (``ORDER BY generated_at
    DESC`` — served by the ascending ``(customer_project_id, generated_at)``
    index 0028 via backward scan; DSQL rejects sort order on index keys,
    m-0756). ``project_ids`` = the PM row-filter (as ``list_appointments``)."""
    where: list[str] = []
    params: list[Any] = []
    if customer_project_id is not None:
        where.append("customer_project_id = %s")
        params.append(customer_project_id)
    if project_ids is not None:
        where.append("customer_project_id = ANY(%s)")
        params.append(list(project_ids))
    total, rows = _paged_query(
        conn,
        table="project_status_report",
        columns=_REPORT_COLUMNS,
        where=where,
        params=params,
        order_by=("generated_at DESC",),
        offset=offset,
        limit=limit,
    )
    return total, rows


# --------------------------------------------------------------------------
# jeopardy roll-up (D4 — read-time aggregation; task 2.2)
# --------------------------------------------------------------------------

#: The bounded-read limit for the report/roll-up projection reads (the
#: showcase scale is dozens of rows per project; R11 bounds the read).
_BOUNDED_READ_LIMIT = 1000


def _order_site_rows(
    conn: Executor, milestone_rows: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The order→covered-site rows (``project_order_site``) of the given
    milestones' orders (the D4 grouping input — one parameterized read per
    distinct order)."""
    order_site_rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for milestone in milestone_rows:
        order_project_id = str(milestone["order_project_id"])
        if order_project_id in seen:
            continue
        seen.add(order_project_id)
        for site_id in site_ids_for_order(conn, order_project_id):
            order_site_rows.append(
                {"order_project_id": order_project_id, "site_id": site_id}
            )
    return order_site_rows


def jeopardy_rollup_inputs(
    conn: Executor, *, project_id: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """The scoped inputs of the D4 jeopardy roll-up (the 3.2 aggregation):
    the project's **in-jeopardy** milestone rows, the order→covered-site
    rows and the project's site rows. Scoped to the requested project only
    (R8 — the caller's scoping decision precedes the query)."""
    _, milestone_rows = list_milestones(
        conn, customer_project_id=project_id, jeopardy=True, limit=_BOUNDED_READ_LIMIT
    )
    _, site_rows = list_sites(
        conn, customer_project_id=project_id, limit=_BOUNDED_READ_LIMIT
    )
    return milestone_rows, _order_site_rows(conn, milestone_rows), site_rows


def report_projection_rows(
    conn: Executor, *, project_id: str, now: datetime
) -> dict[str, Any]:
    """The bounded, project-scoped projection reads of the report snapshot
    (D5 / Flow 4): the project row, sites, milestones, the order→covered-
    site rows, the RAID items and the upcoming appointments. Every read is
    scoped to the requested project (R8)."""
    project_row = get_project_by_id(conn, project_id)
    _, site_rows = list_sites(
        conn, customer_project_id=project_id, limit=_BOUNDED_READ_LIMIT
    )
    _, milestone_rows = list_milestones(
        conn, customer_project_id=project_id, limit=_BOUNDED_READ_LIMIT
    )
    _, ra_item_rows = list_ra_items(
        conn, customer_project_id=project_id, limit=_BOUNDED_READ_LIMIT
    )
    appointment_rows = upcoming_appointments(
        conn, customer_project_id=project_id, now=now, limit=_BOUNDED_READ_LIMIT
    )
    return {
        "project_row": project_row,
        "site_rows": site_rows,
        "milestone_rows": milestone_rows,
        "order_site_rows": _order_site_rows(conn, milestone_rows),
        "ra_item_rows": ra_item_rows,
        "appointment_rows": appointment_rows,
    }


# --------------------------------------------------------------------------
# Audit-history queries (add-entity-audit-trail — the read surface)
# --------------------------------------------------------------------------
# Fixed condition literals per filter (the values are always parameters);
# ``fields=`` is a post-query projection in the read handler, never a SQL
# fragment. The ``(entity_type, entity_id, recorded_at)`` ASYNC index serves
# the entity + time-window query; ``action``/``actor_id``/``actor_type`` are
# predicates over that scan (fine at showcase volumes).

_AUDIT_COLUMNS = (
    "id",
    "entity_type",
    "entity_id",
    "order_id",
    "action",
    "actor_id",
    "actor_type",
    "correlation_id",
    "old_values",
    "new_values",
    "context",
    "recorded_at",
)
_SELECT_AUDIT = (
    "SELECT id, entity_type, entity_id, order_id, action, actor_id, actor_type, "
    "correlation_id, old_values, new_values, context, recorded_at "
    "FROM project_audit_record"
)
_AUDIT_ORDER_BY = "recorded_at DESC"

#: The entity tables the audit trail covers (entity_type → table), for the
#: ICA-09 entity → parent-project resolution and the collection row-filter.
_AUDIT_ENTITY_TABLES = {
    "projectSite": "project_site",
    "projectTask": "project_task",
    "raItem": "project_ra_item",
}


def list_audit_records(
    conn: Executor,
    *,
    entity_id: str | None = None,
    entity_type: str | None = None,
    action: str | None = None,
    actor_id: str | None = None,
    actor_type: str | None = None,
    created_from: datetime | None = None,
    created_to: datetime | None = None,
    entity_ids: Sequence[str] | None = None,
    offset: int = 0,
    limit: int = 50,
) -> tuple[int, list[dict[str, Any]]]:
    """One page of the audit trail (``recorded_at`` descending) plus the total
    count (add-entity-audit-trail — the read surface). ``entity_ids`` is the
    ICA-09 collection row-filter (the entity ids under the caller's assigned
    projects)."""
    where: list[str] = []
    params: list[Any] = []
    if entity_id is not None:
        where.append("entity_id = %s")
        params.append(entity_id)
    if entity_type is not None:
        where.append("entity_type = %s")
        params.append(entity_type)
    if action is not None:
        where.append("action = %s")
        params.append(action)
    if actor_id is not None:
        where.append("actor_id = %s")
        params.append(actor_id)
    if actor_type is not None:
        where.append("actor_type = %s")
        params.append(actor_type)
    if created_from is not None:
        where.append("recorded_at >= %s")
        params.append(created_from)
    if created_to is not None:
        where.append("recorded_at <= %s")
        params.append(created_to)
    if entity_ids is not None:
        where.append("entity_id = ANY(%s)")
        params.append(list(entity_ids))
    return _paged_query(
        conn,
        table="project_audit_record",
        columns=_AUDIT_COLUMNS,
        where=where,
        params=params,
        order_by=(_AUDIT_ORDER_BY,),
        offset=offset,
        limit=limit,
    )


def _audit_entity_getter(entity_type: str) -> Any:
    """The entity loader for an audit ``entity_type`` (the existing per-id
    getters — parameterized, fake-DB-compatible; no SQL built here)."""
    if entity_type == "projectSite":
        return get_site_by_id
    if entity_type == "projectTask":
        return get_task_by_id
    if entity_type == "raItem":
        return get_ra_item_by_id
    raise ValueError(f"unknown audit entity_type {entity_type!r}")


def _audit_entity_types(entity_type: str | None) -> list[str]:
    return [entity_type] if entity_type else list(_AUDIT_ENTITY_TABLES)


def audit_entity_exists(
    conn: Executor, entity_id: str, entity_type: str | None
) -> bool:
    """The PM entity-existence check (design › Handlers): the ``entityId``
    resolves to a ``project_site`` / ``project_task`` / ``project_ra_item`` row
    (of the filtered ``entity_type``, or any when absent). Runs **after**
    authorization, so it leaks nothing."""
    for etype in _audit_entity_types(entity_type):
        if _audit_entity_getter(etype)(conn, entity_id) is not None:
            return True
    return False


def audit_entity_project_customer(
    conn: Executor, entity_id: str, entity_type: str | None
) -> str | None:
    """Resolve the audit entity → its parent project's ``customer_external_id``
    (the ICA-09 per-item decision target). Returns None when the entity (or its
    project) is unknown."""
    for etype in _audit_entity_types(entity_type):
        row = _audit_entity_getter(etype)(conn, entity_id)
        if row is None:
            continue
        project = get_project_by_id(conn, str(row["customer_project_id"]))
        if project is None:
            return None
        return str(project["customer_external_id"])
    return None


def audit_entity_ids_under_projects(
    conn: Executor, project_ids: Sequence[str]
) -> list[str]:
    """The entity ids (sites + tasks + RAID items) under the given projects —
    the ICA-09 collection row-filter for the audit trail (the audit table has
    no project column; scoping resolves through the entity's parent project).

    Uses the existing per-table list queries with the ``project_ids`` row-filter
    (parameterized); showcase volumes make the full id set small. Each table is
    capped at ``_AUDIT_ROW_FILTER_CAP`` rows — beyond it the read truncates,
    fail-closed (entries hidden, never leaked); the cap hit is logged (RC-AUD-6)
    so the truncation is observable."""
    entity_ids: list[str] = []
    for entity, listing in (
        ("projectSite", list_sites),
        ("projectTask", list_tasks),
        ("raItem", list_ra_items),
    ):
        _total, rows = listing(
            conn, project_ids=project_ids, offset=0, limit=_AUDIT_ROW_FILTER_CAP
        )
        if len(rows) >= _AUDIT_ROW_FILTER_CAP:
            logger.warning(
                "audit row-filter hit the %d-row cap for %s — the collection "
                "read is truncated (fail-closed: entries hidden, never leaked)",
                _AUDIT_ROW_FILTER_CAP,
                entity,
            )
        entity_ids.extend(str(row["id"]) for row in rows)
    return entity_ids


# --------------------------------------------------------------------------
# add-project-documents-and-notes — project_document / project_document_version
# / project_document_requirement / project_note (design › Data model; tasks
# 3.3/3.5/3.6). Parameterized SQL only; the versioning invariant (one header
# per identity, monotonic current_version, immutable version rows) is enforced
# by the unique identity index (0061), the conditional UPDATE and the
# UNIQUE (document_id, version) constraint — the lost races propagate to the
# transaction boundary (projection.run_transaction's bounded retry re-reads the
# committed winner).
# --------------------------------------------------------------------------


_DOCUMENT_COLUMNS = (
    "id",
    "name",
    "name_key",
    "description",
    "document_type",
    "customer_project_id",
    "site_id",
    "order_id",
    "scope_key",
    "current_version",
    "created_by",
    "created_at",
    "last_updated",
)
_SELECT_DOCUMENT = (
    "SELECT id, name, name_key, description, document_type, customer_project_id, "
    "site_id, order_id, scope_key, current_version, created_by, created_at, "
    "last_updated FROM project_document"
)
_SELECT_DOCUMENT_BY_IDENTITY = _SELECT_DOCUMENT + (
    " WHERE name_key = %s AND document_type = %s "
    "AND customer_project_id = %s AND scope_key = %s"
)
_INSERT_DOCUMENT = (
    "INSERT INTO project_document (id, name, name_key, description, document_type, "
    "customer_project_id, site_id, order_id, scope_key, current_version, "
    "created_by, created_at, last_updated) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)
# The OCC-conditional version bump: the new current_version is computed in
# Python (the in-memory fake does not evaluate SET arithmetic) and guarded by
# ``WHERE current_version = %s`` — a concurrent bump matches no row (rowcount 0)
# and the caller raises a serialization conflict for the whole-transaction retry.
_UPDATE_DOCUMENT_BUMP = (
    "UPDATE project_document SET name = %s, description = %s, "
    "current_version = %s, last_updated = now() "
    "WHERE id = %s AND current_version = %s"
)


def get_document_header_by_identity(
    conn: Executor,
    *,
    name_key: str,
    document_type: str,
    customer_project_id: str,
    scope_key: str,
) -> dict[str, Any] | None:
    """The document header of the versioning identity (name_key, type, project,
    scope) — the find-or-create's SELECT-first read."""
    rows = _rows_of(
        conn.execute(
            _SELECT_DOCUMENT_BY_IDENTITY,
            (name_key, document_type, customer_project_id, scope_key),
        )
    )
    if not rows:
        return None
    return _row_to_dict(_DOCUMENT_COLUMNS, rows[0])


def get_document_header_by_id(
    conn: Executor, document_id: str
) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_DOCUMENT + " WHERE id = %s", (document_id,)))
    if not rows:
        return None
    return _row_to_dict(_DOCUMENT_COLUMNS, rows[0])


def insert_document_header(
    conn: Executor,
    *,
    document_id: str,
    name: str,
    name_key: str,
    description: str | None,
    document_type: str,
    customer_project_id: str,
    site_id: str | None,
    order_id: str | None,
    scope_key: str,
    created_by: str,
) -> dict[str, Any]:
    """Insert the version-1 header (``current_version = 1``). A concurrent
    same-identity insert raises ``UniqueViolation`` on the identity index — it
    propagates to the transaction boundary (bounded retry re-reads the winner).

    ``created_at``/``last_updated`` are passed explicitly (the DDL DEFAULT
    ``now()`` would otherwise leave the in-memory fake without the timestamps
    the Document resource requires)."""
    now = datetime.now(UTC)
    conn.execute(
        _INSERT_DOCUMENT,
        (
            document_id,
            name,
            name_key,
            description,
            document_type,
            customer_project_id,
            site_id,
            order_id,
            scope_key,
            1,
            created_by,
            now,
            now,
        ),
    )
    row = get_document_header_by_id(conn, document_id)
    assert row is not None  # pragma: no cover — the insert just ran
    return row


def bump_document_header(
    conn: Executor,
    *,
    document_id: str,
    expected_version: int,
    name: str,
    description: str | None,
) -> bool:
    """The OCC-conditional version bump (``WHERE current_version =
    %s``). True when the row matched (the bump applied); False when a
    concurrent bump moved ``current_version`` first — the caller raises a
    serialization conflict so the whole transaction retries (the loser becomes
    version N+1)."""
    result = conn.execute(
        _UPDATE_DOCUMENT_BUMP,
        (name, description, expected_version + 1, document_id, expected_version),
    )
    return _rowcount_of(result) == 1


def list_documents(
    conn: Executor,
    *,
    offset: int = 0,
    limit: int = 50,
    customer_project_id: str | None = None,
    site_id: str | None = None,
    order_id: str | None = None,
    document_type: str | None = None,
    project_ids: list[str] | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """The document collection (headers at their current version). ``project_ids``
    = the PM's assigned project ids (the sub-resource row-filter); ``None`` = no
    row-filter (admin/M2M). Ordered by header creation date ascending, then id
    (the contract's listDocument order)."""
    where: list[str] = []
    params: list[Any] = []
    if customer_project_id is not None:
        where.append("customer_project_id = %s")
        params.append(customer_project_id)
    if site_id is not None:
        where.append("site_id = %s")
        params.append(site_id)
    if order_id is not None:
        where.append("order_id = %s")
        params.append(order_id)
    if document_type is not None:
        where.append("document_type = %s")
        params.append(document_type)
    if project_ids is not None:
        where.append("customer_project_id = ANY(%s)")
        params.append(project_ids)
    total, rows = _paged_query(
        conn,
        table="project_document",
        columns=_DOCUMENT_COLUMNS,
        where=where,
        params=params,
        order_by=("created_at", "id"),
        offset=offset,
        limit=limit,
    )
    return total, rows


def list_project_scope_documents(
    conn: Executor, customer_project_id: str
) -> list[dict[str, Any]]:
    """The project-scope document headers (``site_id IS NULL AND order_id
    IS NULL``) — the status query's project-scope read (one indexed select)."""
    rows = _rows_of(
        conn.execute(
            _SELECT_DOCUMENT + " WHERE customer_project_id = %s AND site_id IS NULL "
            "AND order_id IS NULL",
            (customer_project_id,),
        )
    )
    return [_row_to_dict(_DOCUMENT_COLUMNS, row) for row in rows]


def list_site_scope_documents(
    conn: Executor, *, customer_project_id: str, site_id: str
) -> list[dict[str, Any]]:
    """The site-scope document headers (``site_id = %s``) — the status query's
    site-scope read (one indexed select; the site-status union)."""
    rows = _rows_of(
        conn.execute(
            _SELECT_DOCUMENT + " WHERE customer_project_id = %s AND site_id = %s",
            (customer_project_id, site_id),
        )
    )
    return [_row_to_dict(_DOCUMENT_COLUMNS, row) for row in rows]


_DOCUMENT_VERSION_COLUMNS = (
    "id",
    "document_id",
    "version",
    "file_name",
    "s3_key",
    "mime_type",
    "size_bytes",
    "author",
    "created_at",
)
_SELECT_DOCUMENT_VERSION = (
    "SELECT id, document_id, version, file_name, s3_key, mime_type, size_bytes, "
    "author, created_at FROM project_document_version"
)
_INSERT_DOCUMENT_VERSION = (
    "INSERT INTO project_document_version (id, document_id, version, file_name, "
    "s3_key, mime_type, size_bytes, author, created_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
)


def insert_document_version(
    conn: Executor,
    *,
    version_id: str,
    document_id: str,
    version: int,
    file_name: str,
    s3_key: str,
    mime_type: str,
    size_bytes: int,
    author: str,
) -> dict[str, Any]:
    """Insert the immutable version row. ``UNIQUE (document_id, version)`` is
    the second invariant layer: a duplicate version insert (a buggy retry that
    recomputed the same ``current_version``) raises ``UniqueViolation`` — it
    fails instead of silently overwriting, and the bounded retry re-reads the
    committed header."""
    conn.execute(
        _INSERT_DOCUMENT_VERSION,
        (
            version_id,
            document_id,
            version,
            file_name,
            s3_key,
            mime_type,
            size_bytes,
            author,
            datetime.now(UTC),
        ),
    )
    rows = _rows_of(
        conn.execute(
            _SELECT_DOCUMENT_VERSION + " WHERE document_id = %s AND version = %s",
            (document_id, version),
        )
    )
    return _row_to_dict(_DOCUMENT_VERSION_COLUMNS, rows[0])


def get_document_version(
    conn: Executor, *, document_id: str, version: int
) -> dict[str, Any] | None:
    rows = _rows_of(
        conn.execute(
            _SELECT_DOCUMENT_VERSION + " WHERE document_id = %s AND version = %s",
            (document_id, version),
        )
    )
    if not rows:
        return None
    return _row_to_dict(_DOCUMENT_VERSION_COLUMNS, rows[0])


def list_document_versions(conn: Executor, *, document_id: str) -> list[dict[str, Any]]:
    """The version history, oldest first (version ascending)."""
    rows = _rows_of(
        conn.execute(
            _SELECT_DOCUMENT_VERSION + " WHERE document_id = %s ORDER BY version",
            (document_id,),
        )
    )
    return [_row_to_dict(_DOCUMENT_VERSION_COLUMNS, row) for row in rows]


def list_document_versions_by_ids(
    conn: Executor, document_ids: list[str]
) -> list[dict[str, Any]]:
    """The version rows of several documents in one read (the document list's
    current-version metadata — avoids a per-row query). Ordered by document_id
    then version; the caller groups by document and picks the current version."""
    if not document_ids:
        return []
    rows = _rows_of(
        conn.execute(
            _SELECT_DOCUMENT_VERSION
            + " WHERE document_id = ANY(%s) ORDER BY document_id, version",
            (document_ids,),
        )
    )
    return [_row_to_dict(_DOCUMENT_VERSION_COLUMNS, row) for row in rows]


# --------------------------------------------------------------------------
# project_document_requirement (design › Data model / D5)
# --------------------------------------------------------------------------


_REQUIREMENT_COLUMNS = (
    "id",
    "product_specification_ref",
    "document_type",
    "enabled",
    "created_at",
)
_SELECT_REQUIREMENT = (
    "SELECT id, product_specification_ref, document_type, enabled, created_at "
    "FROM project_document_requirement"
)
_INSERT_REQUIREMENT = (
    "INSERT INTO project_document_requirement (id, product_specification_ref, "
    "document_type, enabled, created_at) VALUES (%s, %s, %s, %s, %s)"
)


def insert_document_requirement(
    conn: Executor,
    *,
    requirement_id: str,
    product_specification_ref: str,
    document_type: str,
    enabled: bool,
) -> dict[str, Any]:
    """Insert a configuration row. A duplicate (spec-ref, type) pair raises
    ``UniqueViolation`` on ``uq_project_document_requirement`` — the handler
    maps it to a 409 ``StateConflict``."""
    conn.execute(
        _INSERT_REQUIREMENT,
        (
            requirement_id,
            product_specification_ref,
            document_type,
            enabled,
            datetime.now(UTC),
        ),
    )
    rows = _rows_of(
        conn.execute(_SELECT_REQUIREMENT + " WHERE id = %s", (requirement_id,))
    )
    return _row_to_dict(_REQUIREMENT_COLUMNS, rows[0])


def get_document_requirement_by_id(
    conn: Executor, requirement_id: str
) -> dict[str, Any] | None:
    rows = _rows_of(
        conn.execute(_SELECT_REQUIREMENT + " WHERE id = %s", (requirement_id,))
    )
    if not rows:
        return None
    return _row_to_dict(_REQUIREMENT_COLUMNS, rows[0])


def get_document_requirement_by_pair(
    conn: Executor, *, product_specification_ref: str, document_type: str
) -> dict[str, Any] | None:
    """The configuration row of a (spec-ref, type) pair — the create handler's
    deterministic duplicate pre-check (the unique constraint is the race-safe
    second layer)."""
    rows = _rows_of(
        conn.execute(
            _SELECT_REQUIREMENT
            + " WHERE product_specification_ref = %s AND document_type = %s",
            (product_specification_ref, document_type),
        )
    )
    if not rows:
        return None
    return _row_to_dict(_REQUIREMENT_COLUMNS, rows[0])


def list_document_requirements(
    conn: Executor,
    *,
    offset: int = 0,
    limit: int = 50,
    product_specification_ref: str | None = None,
    document_type: str | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """The configuration collection, ordered by spec-ref then type (the
    contract's listDocumentRequirement order)."""
    where: list[str] = []
    params: list[Any] = []
    if product_specification_ref is not None:
        where.append("product_specification_ref = %s")
        params.append(product_specification_ref)
    if document_type is not None:
        where.append("document_type = %s")
        params.append(document_type)
    total, rows = _paged_query(
        conn,
        table="project_document_requirement",
        columns=_REQUIREMENT_COLUMNS,
        where=where,
        params=params,
        order_by=("product_specification_ref", "document_type"),
        offset=offset,
        limit=limit,
    )
    return total, rows


def list_enabled_requirements_for_specs(
    conn: Executor, spec_refs: list[str]
) -> list[dict[str, Any]]:
    """The **enabled** configuration rows for the given product-spec refs —
    read at query time (never cached; the config-immediacy scenario)."""
    if not spec_refs:
        return []
    rows = _rows_of(
        conn.execute(
            _SELECT_REQUIREMENT
            + " WHERE enabled = %s AND product_specification_ref = ANY(%s)",
            (True, spec_refs),
        )
    )
    return [_row_to_dict(_REQUIREMENT_COLUMNS, row) for row in rows]


def delete_document_requirement(conn: Executor, requirement_id: str) -> bool:
    """Delete a configuration row (disable = delete; re-create with
    ``enabled``). True when a row was deleted."""
    result = conn.execute(
        "DELETE FROM project_document_requirement WHERE id = %s", (requirement_id,)
    )
    return _rowcount_of(result) == 1


# --------------------------------------------------------------------------
# project_note (design › Data model / D6)
# --------------------------------------------------------------------------


_NOTE_COLUMNS = (
    "id",
    "text",
    "customer_project_id",
    "site_id",
    "order_id",
    "author",
    "created_at",
)
_SELECT_NOTE = (
    "SELECT id, text, customer_project_id, site_id, order_id, author, created_at "
    "FROM project_note"
)
_INSERT_NOTE = (
    "INSERT INTO project_note (id, text, customer_project_id, site_id, order_id, "
    "author, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s)"
)


def insert_note(
    conn: Executor,
    *,
    note_id: str,
    text: str,
    customer_project_id: str,
    site_id: str | None,
    order_id: str | None,
    author: str,
) -> dict[str, Any]:
    """Insert an immutable note (``author`` = the verified JWT sub, never
    client input). No update path exists (immutability by construction)."""
    conn.execute(
        _INSERT_NOTE,
        (
            note_id,
            text,
            customer_project_id,
            site_id,
            order_id,
            author,
            datetime.now(UTC),
        ),
    )
    rows = _rows_of(conn.execute(_SELECT_NOTE + " WHERE id = %s", (note_id,)))
    return _row_to_dict(_NOTE_COLUMNS, rows[0])


def get_note_by_id(conn: Executor, note_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_NOTE + " WHERE id = %s", (note_id,)))
    if not rows:
        return None
    return _row_to_dict(_NOTE_COLUMNS, rows[0])


def list_notes(
    conn: Executor,
    *,
    offset: int = 0,
    limit: int = 50,
    customer_project_id: str | None = None,
    site_id: str | None = None,
    order_id: str | None = None,
    project_ids: list[str] | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """The note collection for a target, **newest first** (``created_at DESC,
    id DESC`` — the composite index serves it via a backward scan). ``project_ids``
    = the PM's assigned project ids (the sub-resource row-filter)."""
    where: list[str] = []
    params: list[Any] = []
    if customer_project_id is not None:
        where.append("customer_project_id = %s")
        params.append(customer_project_id)
    if site_id is not None:
        where.append("site_id = %s")
        params.append(site_id)
    if order_id is not None:
        where.append("order_id = %s")
        params.append(order_id)
    if project_ids is not None:
        where.append("customer_project_id = ANY(%s)")
        params.append(project_ids)
    total, rows = _paged_query(
        conn,
        table="project_note",
        columns=_NOTE_COLUMNS,
        where=where,
        params=params,
        order_by=("created_at DESC", "id DESC"),
        offset=offset,
        limit=limit,
    )
    return total, rows


def delete_note(conn: Executor, note_id: str) -> bool:
    """Delete a note (author-or-admin gated in the domain). True when a row was
    deleted; a repeated delete of a gone note returns False (the handler's 404)."""
    result = conn.execute("DELETE FROM project_note WHERE id = %s", (note_id,))
    return _rowcount_of(result) == 1


# --------------------------------------------------------------------------
# project_order (the status query's read-forward input)
# --------------------------------------------------------------------------


def list_orders_for_project(
    conn: Executor, customer_project_id: str
) -> list[dict[str, Any]]:
    """The project's linked order rows (``order_id`` + ``order_state``) — the
    read-forward input for ``getDocumentRequirementStatus`` (non-cancelled
    orders contribute required types; the cancelled filter is the caller's)."""
    rows = _rows_of(
        conn.execute(
            _SELECT_ORDER + " WHERE customer_project_id = %s",
            (customer_project_id,),
        )
    )
    return [_order_from_row(row) for row in rows]


# --------------------------------------------------------------------------
# assign-projects-through-user-groups (task 4.1): the ownership data layer —
# the conditional ownership updates, the assignment history and rule SQL, the
# group queue, the eligible-target statements and the unassigned queue
# (design › Data model › Repository and domain SQL; ADR-0053). Module-level
# constants only; every value is a bound parameter (%s).
# --------------------------------------------------------------------------

#: The shared unassigned-queue predicate: a project is unassigned only when
#: BOTH owner columns are NULL (the one-owner invariant, migration 0161).
_UNASSIGNED_WHERE = ("owner_user_id IS NULL", "owner_group_id IS NULL")
_SELECT_UNASSIGNED = select_from(
    _PROJECT_COLUMNS,
    "project_customer_project",
    where=_UNASSIGNED_WHERE,
    order_by=("created_at ASC",),
    limit_offset=True,
)
_COUNT_UNASSIGNED = count_from("project_customer_project", where=_UNASSIGNED_WHERE)


def list_unassigned_projects(
    conn: Executor, *, offset: int, limit: int
) -> tuple[int, list[dict[str, Any]]]:
    """The shared unassigned queue, FIFO by ``created_at`` (the partial index
    ``idx_project_customer_project_unassigned_v2`` serves it — both owner
    columns NULL). Returns ``(total, page)`` for the TMF630 paging headers."""
    count_rows = _rows_of(conn.execute(_COUNT_UNASSIGNED))
    total = int(count_rows[0][0]) if count_rows else 0
    rows = _rows_of(conn.execute(_SELECT_UNASSIGNED, (limit, offset)))
    return total, [_row_to_dict(_PROJECT_COLUMNS, row) for row in rows]


def count_unassigned_projects(conn: Executor) -> int:
    rows = _rows_of(conn.execute(_COUNT_UNASSIGNED))
    return int(rows[0][0]) if rows else 0


#: Claim — the caller claims for themselves. The WHERE carries the membership
#: predicate beside the owner predicate (ISS-1 defence in depth): an empty
#: membership list matches only an unassigned row (``owner_group_id IS NULL``),
#: and a row reassigned to a group the caller does not belong to cannot match.
_CLAIM_UPDATE = (
    "UPDATE project_customer_project SET owner_user_id = %s, "
    "owner_group_id = NULL, updated_at = now() "
    "WHERE id = %s AND owner_user_id IS NULL "
    "AND (owner_group_id IS NULL OR owner_group_id = ANY(%s))"
)
#: Assign/transfer to a person — clears any group owner, guarded by the loaded
#: previous owner pair (one owner at a time).
_ASSIGN_PERSON_UPDATE = (
    "UPDATE project_customer_project SET owner_user_id = %s, "
    "owner_group_id = NULL, updated_at = now() "
    "WHERE id = %s AND state = 'active' "
    "AND ((owner_user_id IS NULL AND owner_group_id IS NULL) "
    "OR owner_user_id = %s OR owner_group_id = %s)"
)
#: Assign/transfer to a user group — clears any person owner (the mirror).
_ASSIGN_GROUP_UPDATE = (
    "UPDATE project_customer_project SET owner_group_id = %s, "
    "owner_user_id = NULL, updated_at = now() "
    "WHERE id = %s AND state = 'active' "
    "AND ((owner_user_id IS NULL AND owner_group_id IS NULL) "
    "OR owner_user_id = %s OR owner_group_id = %s)"
)
#: The append-only ownership history row — both owner pairs, the mode and the
#: actor, written in the same transaction as the conditional update and the
#: outbox event.
_ASSIGNMENT_HISTORY_INSERT = (
    "INSERT INTO project_assignment_history "
    "(customer_project_id, previous_owner_user_id, previous_owner_group_id, "
    "owner_user_id, owner_group_id, mode, actor_user_id, acted_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
)


def claim_project(
    conn: Executor,
    *,
    project_id: str,
    caller_user_id: str,
    member_group_ids: Sequence[str],
) -> bool:
    """The claim conditional UPDATE. ``member_group_ids`` is the caller's
    ``identity_user_group_member`` group ids, resolved once per request and
    reused as the Cedar ``memberGroups`` set and this SQL ``ANY(%s)`` bind.
    True when the row matched (the claim won); False when 0 rows matched (the
    caller re-reads and raises 409 ``AlreadyClaimed``)."""
    result = conn.execute(
        _CLAIM_UPDATE, (caller_user_id, project_id, list(member_group_ids))
    )
    return _rowcount_of(result) > 0


def assign_project_to_person(
    conn: Executor,
    *,
    project_id: str,
    target_owner: str,
    previous_owner_user_id: str | None,
    previous_owner_group_id: str | None,
) -> bool:
    """The assign/transfer conditional UPDATE to a person (clears any group
    owner). The loaded previous owner pair is carried in the WHERE: a
    concurrent change re-evaluates to 409 ``StateConflict`` (0 rows matched)."""
    result = conn.execute(
        _ASSIGN_PERSON_UPDATE,
        (target_owner, project_id, previous_owner_user_id, previous_owner_group_id),
    )
    return _rowcount_of(result) > 0


def assign_project_to_group(
    conn: Executor,
    *,
    project_id: str,
    target_group_id: str,
    previous_owner_user_id: str | None,
    previous_owner_group_id: str | None,
) -> bool:
    """The assign/transfer conditional UPDATE to a user group (clears any
    person owner). The group's existence is re-checked on the same connection
    before this runs (``galaxy_common.directory.group_exists_in``)."""
    result = conn.execute(
        _ASSIGN_GROUP_UPDATE,
        (
            target_group_id,
            project_id,
            previous_owner_user_id,
            previous_owner_group_id,
        ),
    )
    return _rowcount_of(result) > 0


def insert_assignment_history(
    conn: Executor,
    *,
    project_id: str,
    previous_owner_user_id: str | None,
    previous_owner_group_id: str | None,
    owner_user_id: str | None,
    owner_group_id: str | None,
    mode: str,
    actor_user_id: str,
    acted_at: datetime,
) -> None:
    """Append one ``project_assignment_history`` row (one per accepted
    ownership change, in the same transaction as the update and the outbox
    row; ``mode`` is one of claim|assign|transfer|rule)."""
    conn.execute(
        _ASSIGNMENT_HISTORY_INSERT,
        (
            project_id,
            previous_owner_user_id,
            previous_owner_group_id,
            owner_user_id,
            owner_group_id,
            mode,
            actor_user_id,
            acted_at,
        ),
    )


# --------------------------------------------------------------------------
# project_assignment_rule — both target columns (person or user group)
# --------------------------------------------------------------------------

_RULE_COLUMNS = (
    "id",
    "priority",
    "customer_external_id",
    "target_user_id",
    "target_group_id",
    "active",
    "created_at",
    "updated_at",
)
_SELECT_ACTIVE_RULES = select_from(
    _RULE_COLUMNS,
    "project_assignment_rule",
    where=("active = %s",),
    order_by=("priority ASC",),
)
_SELECT_RULE_BY_ID = select_from(
    _RULE_COLUMNS, "project_assignment_rule", where=("id = %s",)
)
_INSERT_RULE = (
    "INSERT INTO project_assignment_rule "
    "(id, priority, customer_external_id, target_user_id, target_group_id, "
    "active) VALUES (%s, %s, %s, %s, %s, %s)"
)
_UPDATE_RULE = (
    "UPDATE project_assignment_rule SET priority = %s, customer_external_id = %s, "
    "target_user_id = %s, target_group_id = %s, active = %s, updated_at = now() "
    "WHERE id = %s"
)
_DELETE_RULE = "DELETE FROM project_assignment_rule WHERE id = %s"


def get_assignment_rule_by_id(conn: Executor, rule_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_RULE_BY_ID, (rule_id,)))
    if not rows:
        return None
    return _row_to_dict(_RULE_COLUMNS, rows[0])


def list_active_assignment_rules(conn: Executor) -> list[dict[str, Any]]:
    """The active rules in configured order (``priority`` ascending — the
    deterministic first-match order)."""
    rows = _rows_of(conn.execute(_SELECT_ACTIVE_RULES, (True,)))
    return [_row_to_dict(_RULE_COLUMNS, row) for row in rows]


def list_assignment_rules(
    conn: Executor,
    *,
    offset: int = 0,
    limit: int = 50,
    active: bool | None = None,
    customer_external_id: str | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    where: list[str] = []
    params: list[Any] = []
    if active is not None:
        where.append("active = %s")
        params.append(active)
    if customer_external_id is not None:
        where.append("customer_external_id = %s")
        params.append(customer_external_id)
    total, rows = _paged_query(
        conn,
        table="project_assignment_rule",
        columns=_RULE_COLUMNS,
        where=where,
        params=params,
        order_by=("priority ASC",),
        offset=offset,
        limit=limit,
    )
    return total, rows


def insert_assignment_rule(
    conn: Executor,
    *,
    rule_id: str,
    priority: int,
    customer_external_id: str,
    target_user_id: str | None,
    target_group_id: str | None,
    active: bool,
) -> dict[str, Any]:
    """Insert a rule with exactly one target column set (the caller validates
    the pair; the DB ``CHECK`` ck_project_assignment_rule_one_target is the
    backstop)."""
    conn.execute(
        _INSERT_RULE,
        (
            rule_id,
            priority,
            customer_external_id,
            target_user_id,
            target_group_id,
            active,
        ),
    )
    rows = _rows_of(conn.execute(_SELECT_RULE_BY_ID, (rule_id,)))
    return _row_to_dict(_RULE_COLUMNS, rows[0])


def update_assignment_rule(
    conn: Executor,
    *,
    rule_id: str,
    priority: int,
    customer_external_id: str,
    target_user_id: str | None,
    target_group_id: str | None,
    active: bool,
) -> dict[str, Any]:
    conn.execute(
        _UPDATE_RULE,
        (
            priority,
            customer_external_id,
            target_user_id,
            target_group_id,
            active,
            rule_id,
        ),
    )
    rows = _rows_of(conn.execute(_SELECT_RULE_BY_ID, (rule_id,)))
    return _row_to_dict(_RULE_COLUMNS, rows[0])


def delete_assignment_rule(conn: Executor, *, rule_id: str) -> None:
    conn.execute(_DELETE_RULE, (rule_id,))


# --------------------------------------------------------------------------
# The group queue — project_customer_project WHERE owner_group_id …
# --------------------------------------------------------------------------

#: The three group-queue predicates (constants only; every value bound).
_GROUP_QUEUE_ALL_WHERE = ("owner_group_id IS NOT NULL",)
_GROUP_QUEUE_SCOPED_WHERE = ("owner_group_id = ANY(%s)",)
_GROUP_QUEUE_ONE_WHERE = ("owner_group_id = %s",)
#: FIFO within the queue with the id tie-breaker (the partial index
#: idx_project_customer_project_group_queue is on (owner_group_id, created_at)).
_GROUP_QUEUE_ORDER_BY = ("created_at ASC", "id ASC")


def group_queue_where(
    *,
    group_id: str | None = None,
    group_ids: Sequence[str] | None = None,
    admin: bool = False,
) -> tuple[tuple[str, ...], list[Any]]:
    """Pick the group-queue predicate and its bound parameters.

    A named group → ``_GROUP_QUEUE_ONE_WHERE``; a platform admin with no group
    named → ``_GROUP_QUEUE_ALL_WHERE``; otherwise the caller's covered groups →
    ``_GROUP_QUEUE_SCOPED_WHERE`` (a caller in no group binds the empty list,
    which matches nothing)."""
    if group_id is not None:
        return _GROUP_QUEUE_ONE_WHERE, [group_id]
    if admin:
        return _GROUP_QUEUE_ALL_WHERE, []
    return _GROUP_QUEUE_SCOPED_WHERE, [list(group_ids or ())]


def list_group_queue(
    conn: Executor,
    *,
    offset: int = 0,
    limit: int = 50,
    group_id: str | None = None,
    group_ids: Sequence[str] | None = None,
    admin: bool = False,
) -> tuple[int, list[dict[str, Any]]]:
    """The group-queue page (FIFO: ``created_at ASC, id ASC``) and its total
    count — one count plus one page statement composed from the constants."""
    where, params = group_queue_where(
        group_id=group_id, group_ids=group_ids, admin=admin
    )
    total, rows = _paged_query(
        conn,
        table="project_customer_project",
        columns=_PROJECT_COLUMNS,
        where=where,
        params=params,
        order_by=_GROUP_QUEUE_ORDER_BY,
        offset=offset,
        limit=limit,
    )
    return total, rows


# --------------------------------------------------------------------------
# The eligible-target SQL (kind=person for a project or a task; kind=group)
# (design › Data model › Repository and domain SQL; ADV-2)
# --------------------------------------------------------------------------

#: The single shared display-name expression — must equal
#: ``galaxy_common.directory.DISPLAY_NAME_SQL`` (pinned by test_repository).
_DISPLAY_NAME_SQL = (
    "COALESCE(NULLIF(btrim(u.display_name), ''), NULLIF(u.email, ''), u.user_id)"
)
#: Eligibility for a project target: an active user holding the project-manager
#: role whose effective coverage (direct ∪ group) covers the project's customer.
_ELIGIBLE_PERSON_WHERE = (
    "u.status = 'active' "
    "AND EXISTS (SELECT 1 FROM identity_user_role ur "
    "JOIN identity_role r ON r.id = ur.role_id "
    "WHERE ur.user_id = u.user_id AND r.name = 'customerProjectManager') "
    "AND (EXISTS (SELECT 1 FROM identity_customer_assignment ca "
    "WHERE ca.user_id = u.user_id AND ca.customer_key = %s) "
    "OR EXISTS (SELECT 1 FROM identity_user_group_member m "
    "JOIN identity_user_group_customer c ON c.group_id = m.group_id "
    "WHERE m.user_id = u.user_id AND c.customer_key = %s))"
)
#: Appended for a group-owned project read by the owning group's administrator
#: (target group = owner group).
_ELIGIBLE_PERSON_GROUP_PREDICATE = (
    " AND EXISTS (SELECT 1 FROM identity_user_group_member gm "
    "WHERE gm.user_id = u.user_id AND gm.group_id = %s)"
)
#: Appended when ``search`` is present: the bound pattern ``%<escaped>%``
#: matches the display-name expression or a group name (``ILIKE %s ESCAPE
#: '\'`` — the one shared escape_like rule; a user with a label never matches
#: by identifier). The display-name expression repeats the ``_DISPLAY_NAME_SQL``
#: text inside a pure literal so the constant composes statically.
_ELIGIBLE_PERSON_SEARCH_PREDICATE = (
    " AND (COALESCE(NULLIF(btrim(u.display_name), ''), NULLIF(u.email, ''), "
    "u.user_id) ILIKE %s ESCAPE '\\' "
    "OR EXISTS (SELECT 1 FROM identity_user_group_member sm "
    "JOIN identity_user_group g ON g.id = sm.group_id "
    "WHERE sm.user_id = u.user_id AND g.name ILIKE %s ESCAPE '\\'))"
)
#: Eligibility for a task target: any active user other than the task's
#: current owner (``None`` binds ``''``, excluding nobody).
_ELIGIBLE_TASK_WHERE = "u.status = 'active' AND u.user_id <> COALESCE(%s, '')"
#: The eligible-group search predicate: every group, narrowed by name.
_ELIGIBLE_GROUP_SEARCH_PREDICATE = " WHERE g.name ILIKE %s ESCAPE '\\'"
_ELIGIBLE_PERSON_ORDER_LIMIT = (
    " ORDER BY display_name ASC, u.user_id ASC LIMIT %s OFFSET %s"
)
_ELIGIBLE_GROUP_ORDER_LIMIT = (
    " ORDER BY g.name_normalized ASC, g.id ASC LIMIT %s OFFSET %s"
)

# The complete statements per variant, composed from the pure constants above
# (module-level statically-constant concatenation — no runtime composition).
_ELIGIBLE_PERSON_COUNT_SQL = (
    "SELECT count(*) FROM identity_user u WHERE " + _ELIGIBLE_PERSON_WHERE
)
_ELIGIBLE_PERSON_PAGE_SQL = (
    "SELECT u.user_id, " + _DISPLAY_NAME_SQL + " AS display_name "
    "FROM identity_user u WHERE "
    + _ELIGIBLE_PERSON_WHERE
    + _ELIGIBLE_PERSON_ORDER_LIMIT
)
_ELIGIBLE_PERSON_GROUP_COUNT_SQL = (
    "SELECT count(*) FROM identity_user u WHERE "
    + _ELIGIBLE_PERSON_WHERE
    + _ELIGIBLE_PERSON_GROUP_PREDICATE
)
_ELIGIBLE_PERSON_GROUP_PAGE_SQL = (
    "SELECT u.user_id, " + _DISPLAY_NAME_SQL + " AS display_name "
    "FROM identity_user u WHERE "
    + _ELIGIBLE_PERSON_WHERE
    + _ELIGIBLE_PERSON_GROUP_PREDICATE
    + _ELIGIBLE_PERSON_ORDER_LIMIT
)
_ELIGIBLE_PERSON_SEARCH_COUNT_SQL = (
    "SELECT count(*) FROM identity_user u WHERE "
    + _ELIGIBLE_PERSON_WHERE
    + _ELIGIBLE_PERSON_SEARCH_PREDICATE
)
_ELIGIBLE_PERSON_SEARCH_PAGE_SQL = (
    "SELECT u.user_id, " + _DISPLAY_NAME_SQL + " AS display_name "
    "FROM identity_user u WHERE "
    + _ELIGIBLE_PERSON_WHERE
    + _ELIGIBLE_PERSON_SEARCH_PREDICATE
    + _ELIGIBLE_PERSON_ORDER_LIMIT
)
_ELIGIBLE_PERSON_GROUP_SEARCH_COUNT_SQL = (
    "SELECT count(*) FROM identity_user u WHERE "
    + _ELIGIBLE_PERSON_WHERE
    + _ELIGIBLE_PERSON_GROUP_PREDICATE
    + _ELIGIBLE_PERSON_SEARCH_PREDICATE
)
_ELIGIBLE_PERSON_GROUP_SEARCH_PAGE_SQL = (
    "SELECT u.user_id, " + _DISPLAY_NAME_SQL + " AS display_name "
    "FROM identity_user u WHERE "
    + _ELIGIBLE_PERSON_WHERE
    + _ELIGIBLE_PERSON_GROUP_PREDICATE
    + _ELIGIBLE_PERSON_SEARCH_PREDICATE
    + _ELIGIBLE_PERSON_ORDER_LIMIT
)
_ELIGIBLE_TASK_COUNT_SQL = (
    "SELECT count(*) FROM identity_user u WHERE " + _ELIGIBLE_TASK_WHERE
)
_ELIGIBLE_TASK_PAGE_SQL = (
    "SELECT u.user_id, " + _DISPLAY_NAME_SQL + " AS display_name "
    "FROM identity_user u WHERE " + _ELIGIBLE_TASK_WHERE + _ELIGIBLE_PERSON_ORDER_LIMIT
)
_ELIGIBLE_TASK_SEARCH_COUNT_SQL = (
    "SELECT count(*) FROM identity_user u WHERE "
    + _ELIGIBLE_TASK_WHERE
    + _ELIGIBLE_PERSON_SEARCH_PREDICATE
)
_ELIGIBLE_TASK_SEARCH_PAGE_SQL = (
    "SELECT u.user_id, " + _DISPLAY_NAME_SQL + " AS display_name "
    "FROM identity_user u WHERE "
    + _ELIGIBLE_TASK_WHERE
    + _ELIGIBLE_PERSON_SEARCH_PREDICATE
    + _ELIGIBLE_PERSON_ORDER_LIMIT
)
_ELIGIBLE_GROUP_COUNT_SQL = "SELECT count(*) FROM identity_user_group g"
_ELIGIBLE_GROUP_PAGE_SQL = (
    "SELECT g.id, g.name FROM identity_user_group g" + _ELIGIBLE_GROUP_ORDER_LIMIT
)
_ELIGIBLE_GROUP_SEARCH_COUNT_SQL = (
    _ELIGIBLE_GROUP_COUNT_SQL + _ELIGIBLE_GROUP_SEARCH_PREDICATE
)
_ELIGIBLE_GROUP_SEARCH_PAGE_SQL = (
    "SELECT g.id, g.name FROM identity_user_group g"
    + _ELIGIBLE_GROUP_SEARCH_PREDICATE
    + _ELIGIBLE_GROUP_ORDER_LIMIT
)


def eligible_person_statements(
    *, task: bool = False, group_filter: bool = False, search: bool = False
) -> tuple[str, str]:
    """The ``(count, page)`` SQL for the ``kind=person`` eligible-target read.

    ``task`` selects the active-user-minus-current-owner predicate; otherwise
    the project predicate (active project manager covering the customer, plus
    the owning group's membership when ``group_filter``). ``search`` appends
    the escaped display-name / group-name ``ILIKE %s ESCAPE '\\'`` predicate.
    Bound parameters in order: project → the customer external id twice; task →
    the task's current owner (``None`` → ``''``); ``group_filter`` → the group
    id; ``search`` → the pattern ``%<escape_like(search)>%`` twice; then
    ``limit``, ``offset`` on the page statement."""
    if task:
        if search:
            return _ELIGIBLE_TASK_SEARCH_COUNT_SQL, _ELIGIBLE_TASK_SEARCH_PAGE_SQL
        return _ELIGIBLE_TASK_COUNT_SQL, _ELIGIBLE_TASK_PAGE_SQL
    if group_filter and search:
        return (
            _ELIGIBLE_PERSON_GROUP_SEARCH_COUNT_SQL,
            _ELIGIBLE_PERSON_GROUP_SEARCH_PAGE_SQL,
        )
    if group_filter:
        return _ELIGIBLE_PERSON_GROUP_COUNT_SQL, _ELIGIBLE_PERSON_GROUP_PAGE_SQL
    if search:
        return _ELIGIBLE_PERSON_SEARCH_COUNT_SQL, _ELIGIBLE_PERSON_SEARCH_PAGE_SQL
    return _ELIGIBLE_PERSON_COUNT_SQL, _ELIGIBLE_PERSON_PAGE_SQL


def eligible_group_statements(*, search: bool = False) -> tuple[str, str]:
    """The ``(count, page)`` SQL for the ``kind=group`` eligible-target read
    (every user group by name; ``search`` narrows by name with the escaped
    ``ILIKE %s ESCAPE '\\'`` predicate). ``limit``/``offset`` bind on the
    page statement."""
    if search:
        return _ELIGIBLE_GROUP_SEARCH_COUNT_SQL, _ELIGIBLE_GROUP_SEARCH_PAGE_SQL
    return _ELIGIBLE_GROUP_COUNT_SQL, _ELIGIBLE_GROUP_PAGE_SQL
