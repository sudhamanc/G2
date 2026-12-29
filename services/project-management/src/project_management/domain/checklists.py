"""``domain.checklists`` — templates, instantiation, gates, completion and the
immutable acceptance archive (add-pm-assignment-and-checklists, task 4.4;
design D5/D6/D7).

- **Templates** are DSQL configuration (``project_checklist_template`` +
  ``project_checklist_template_item``). Items are **immutable after create**
  (recreate to change); a template with project instances is refused deletion
  with 409 ``TemplateInUse``. **Closure invariant** (revised spec): a
  ``kind = closure`` template MUST contain a mandatory item with
  ``item_key = customerAcceptance`` — create and update validate it and
  answer 400 ``ClosureAcceptanceItemRequired`` otherwise (nothing written,
  no audit row, no event); the update re-validates the stored items.
- **Instantiation** runs in the **creation transaction**: for each kind the
  selected template (explicit ``handoffTemplateId``/``closureTemplateId`` on
  the manual path — the template must exist **and** match the kind, else 404
  ``NotFound`` and the creation transaction does not commit; else the default
  = the **lowest-``priority`` active template** of the kind; none active → no
  instance). Items are **copied** (label, mandatory, item_key, default owner)
  so template edits never touch instances. The unique index (M17) makes a
  redelivered creation event a no-op (23505 → re-read the committed instance).
- **Gates** count open mandatory items **inside the gate transaction** (D6 —
  no check-then-act window).
- **Completion** is a conditional ``open → complete`` (0 rows → idempotent 200
  no-op, no second event). The reserved ``customerAcceptance`` item of a
  **closure** checklist captures one immutable ``project_customer_acceptance``
  row **in the same transaction** (D7); the table has **no UPDATE/DELETE
  statement anywhere** and no mutation route — alter/delete attempts answer 409
  ``ImmutableRecord``.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import psycopg.errors
from galaxy_common import db
from galaxy_common.db import (
    ConnectionProvider,
    Executor,
    _rows_of,
    count_from,
    select_from,
)
from galaxy_common.events import OutboxRow
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from project_management import domain, events, repository
from project_management.domain import assignment as assignment_domain

__all__ = [
    "GATE_OPEN_MANDATORY_CHECKLIST_ITEMS",
    "GATE_OPEN_MANDATORY_CLOSURE_ITEMS",
    "checklist_ids_for_projects",
    "complete_checklist_item",
    "count_open_mandatory_items",
    "create_template",
    "delete_template",
    "ensure_closure_gate",
    "gate_closure_open_items",
    "get_acceptance",
    "get_checklist",
    "get_checklist_item",
    "get_template",
    "instantiate_checklists",
    "list_acceptances",
    "list_checklist_items",
    "list_checklists",
    "list_open_mandatory_items",
    "list_templates",
    "mark_ready_for_execution",
    "update_template",
]

KIND_HANDOFF = "handoff"
KIND_CLOSURE = "closure"
KINDS = (KIND_HANDOFF, KIND_CLOSURE)

#: The reserved closure item key that captures the customer acceptance (D7).
CUSTOMER_ACCEPTANCE_ITEM_KEY = "customerAcceptance"

_TEMPLATE_COLUMNS = (
    "id",
    "kind",
    "name",
    "priority",
    "active",
    "created_at",
    "updated_at",
)
_SELECT_TEMPLATE_BY_ID = select_from(
    _TEMPLATE_COLUMNS, "project_checklist_template", where=("id = %s",)
)
_SELECT_TEMPLATES_BY_KIND = select_from(
    _TEMPLATE_COLUMNS,
    "project_checklist_template",
    where=("kind = %s", "active = %s"),
    order_by=("priority ASC",),
)
_INSERT_TEMPLATE = (
    "INSERT INTO project_checklist_template (id, kind, name, priority, active) "
    "VALUES (%s, %s, %s, %s, %s)"
)
_UPDATE_TEMPLATE = (
    "UPDATE project_checklist_template SET name = %s, active = %s, updated_at = now() "
    "WHERE id = %s"
)
_DELETE_TEMPLATE = "DELETE FROM project_checklist_template WHERE id = %s"

_TEMPLATE_ITEM_COLUMNS = (
    "id",
    "template_id",
    "label",
    "mandatory",
    "item_key",
    "default_owner_user_id",
    "document_type_binding",
    "position",
)
_SELECT_TEMPLATE_ITEMS = select_from(
    _TEMPLATE_ITEM_COLUMNS,
    "project_checklist_template_item",
    where=("template_id = %s",),
    order_by=("position ASC",),
)
_DELETE_TEMPLATE_ITEMS = (
    "DELETE FROM project_checklist_template_item WHERE template_id = %s"
)
_INSERT_TEMPLATE_ITEM = (
    "INSERT INTO project_checklist_template_item "
    "(id, template_id, label, mandatory, item_key, default_owner_user_id, position) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s)"
)

_CHECKLIST_COLUMNS = ("id", "customer_project_id", "kind", "template_id", "created_at")
_SELECT_CHECKLIST_BY_ID = select_from(
    _CHECKLIST_COLUMNS, "project_checklist", where=("id = %s",)
)
_SELECT_CHECKLIST_BY_PROJECT_KIND = select_from(
    _CHECKLIST_COLUMNS,
    "project_checklist",
    where=("customer_project_id = %s", "kind = %s"),
)
_INSERT_CHECKLIST = (
    "INSERT INTO project_checklist (id, customer_project_id, kind, template_id) "
    "VALUES (%s, %s, %s, %s)"
)
_COUNT_CHECKLISTS_BY_TEMPLATE = count_from(
    "project_checklist", where=("template_id = %s",)
)
_SELECT_CHECKLIST_IDS_FOR_PROJECTS = select_from(
    ("id",),
    "project_checklist",
    where=("customer_project_id = ANY(%s)",),
)

_ITEM_COLUMNS = (
    "id",
    "project_checklist_id",
    "template_item_id",
    "item_key",
    "label",
    "mandatory",
    "state",
    "assigned_to_user_id",
    "completed_by_user_id",
    "completed_at",
    "created_at",
)
_SELECT_ITEM_BY_ID = select_from(
    _ITEM_COLUMNS, "project_checklist_item", where=("id = %s",)
)
_SELECT_ITEMS_BY_CHECKLIST = select_from(
    _ITEM_COLUMNS, "project_checklist_item", where=("project_checklist_id = %s",)
)
_INSERT_ITEM = (
    "INSERT INTO project_checklist_item "
    "(id, project_checklist_id, template_item_id, item_key, label, mandatory, "
    "state, assigned_to_user_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
)
_COMPLETE_ITEM = (
    "UPDATE project_checklist_item SET state = 'complete', completed_by_user_id = %s, "
    "completed_at = %s WHERE id = %s AND state = 'open'"
)
_OPEN_MANDATORY_WHERE = (
    "project_checklist_id = %s",
    "mandatory = %s",
    "state = %s",
)
_COUNT_OPEN_MANDATORY = count_from(
    "project_checklist_item", where=_OPEN_MANDATORY_WHERE
)
_LIST_OPEN_MANDATORY = select_from(
    _ITEM_COLUMNS,
    "project_checklist_item",
    where=_OPEN_MANDATORY_WHERE,
    order_by=("created_at ASC",),
)
_SET_READY = (
    "UPDATE project_customer_project SET execution_readiness = 'ready', "
    "updated_at = now() WHERE id = %s"
)

_ACCEPTANCE_COLUMNS = (
    "id",
    "customer_project_id",
    "accepted_by_user_id",
    "accepted_at",
    "evidence_reference",
)
_SELECT_ACCEPTANCE_BY_ID = select_from(
    _ACCEPTANCE_COLUMNS, "project_customer_acceptance", where=("id = %s",)
)
_SELECT_ACCEPTANCE_BY_PROJECT = select_from(
    _ACCEPTANCE_COLUMNS,
    "project_customer_acceptance",
    where=("customer_project_id = %s",),
)
_INSERT_ACCEPTANCE = (
    "INSERT INTO project_customer_acceptance "
    "(id, customer_project_id, accepted_by_user_id, accepted_at, evidence_reference) "
    "VALUES (%s, %s, %s, %s, %s)"
)


# --------------------------------------------------------------------------
# Error helpers
# --------------------------------------------------------------------------


def _template_in_use(template_id: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT,
        reason="TemplateInUse",
        message=f"Checklist template {template_id} has project instances and cannot be deleted",
    )


def _immutable_record() -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT,
        reason="ImmutableRecord",
        message="The customer-acceptance record is immutable",
    )


def _closure_acceptance_item_required() -> TmfApiError:
    """400 ``ClosureAcceptanceItemRequired`` (revised spec › Checklist
    templates are configurable): a closure template without a mandatory
    ``customerAcceptance`` item is refused and nothing is written."""
    return TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="ClosureAcceptanceItemRequired",
        message=(
            "A closure checklist template must include a mandatory item with "
            f"item_key '{CUSTOMER_ACCEPTANCE_ITEM_KEY}'"
        ),
    )


def _require_closure_acceptance_item(
    kind: str, items: Sequence[dict[str, Any]]
) -> None:
    """The closure template invariant: ``kind = closure`` templates MUST carry
    at least one item with ``mandatory = true`` and
    ``item_key = customerAcceptance``; a handoff template has no such
    requirement. Raises 400 ``ClosureAcceptanceItemRequired`` otherwise."""
    if kind != KIND_CLOSURE:
        return
    has_acceptance = any(
        bool(item.get("mandatory", False))
        and item.get("item_key") == CUSTOMER_ACCEPTANCE_ITEM_KEY
        for item in items
    )
    if not has_acceptance:
        raise _closure_acceptance_item_required()


def _gate_conflict(reason: str, open_items: list[dict[str, Any]]) -> TmfApiError:
    """The 409 gate refusal (``GateConflictError``): the TMF ``Error`` body
    extended with ``openItems[]`` (id + label + mandatory) naming each open
    mandatory item (the spec's "refused with 409 naming the open items"). The
    ``message`` names them too. No event is published for a rejected command."""
    names = ", ".join(f"{item['id']} ({item['label']})" for item in open_items)
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT,
        reason=reason,
        message=f"{reason}: open mandatory items: {names}",
        extra={
            "openItems": [
                {"id": str(item["id"]), "label": item["label"], "mandatory": True}
                for item in open_items
            ]
        },
    )


def _rowcount_of(result: Any) -> int:
    rowcount = getattr(result, "rowcount", None)
    return rowcount if isinstance(rowcount, int) else 0


def _row_to_dict(columns: Sequence[str], row: Sequence[Any]) -> dict[str, Any]:
    return dict(zip(columns, row, strict=True))


# --------------------------------------------------------------------------
# Template reads
# --------------------------------------------------------------------------


def _template_items(conn: Executor, template_id: str) -> list[dict[str, Any]]:
    rows = _rows_of(conn.execute(_SELECT_TEMPLATE_ITEMS, (template_id,)))
    return [_row_to_dict(_TEMPLATE_ITEM_COLUMNS, row) for row in rows]


def get_template(
    provider: ConnectionProvider | None, template_id: str
) -> dict[str, Any] | None:
    """The template with its items (``items`` key)."""

    def work(conn: Executor) -> dict[str, Any] | None:
        rows = _rows_of(conn.execute(_SELECT_TEMPLATE_BY_ID, (template_id,)))
        if not rows:
            return None
        template = _row_to_dict(_TEMPLATE_COLUMNS, rows[0])
        template["items"] = _template_items(conn, template_id)
        return template

    return db.transaction(work, provider=provider)


def list_templates(
    provider: ConnectionProvider | None,
    *,
    offset: int,
    limit: int,
    kind: str | None = None,
    active: bool | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    fragments: list[str] = []
    params: list[Any] = []
    if kind is not None:
        fragments.append("kind = %s")
        params.append(kind)
    if active is not None:
        fragments.append("active = %s")
        params.append(active)
    where = tuple(fragments)
    count_sql = count_from("project_checklist_template", where=where)
    page_sql = select_from(
        _TEMPLATE_COLUMNS,
        "project_checklist_template",
        where=where,
        order_by=("priority ASC",),
        limit_offset=True,
    )

    def work(conn: Executor) -> tuple[int, list[dict[str, Any]]]:
        count_rows = _rows_of(conn.execute(count_sql, tuple(params)))
        total = int(count_rows[0][0]) if count_rows else 0
        rows = _rows_of(conn.execute(page_sql, (*params, limit, offset)))
        templates = [_row_to_dict(_TEMPLATE_COLUMNS, row) for row in rows]
        for template in templates:
            template["items"] = _template_items(conn, str(template["id"]))
        return total, templates

    return db.transaction(work, provider=provider)


# --------------------------------------------------------------------------
# Template CRUD (items immutable after create; TM-5 audit same-txn)
# --------------------------------------------------------------------------


def create_template(
    provider: ConnectionProvider | None,
    *,
    kind: str,
    name: str,
    priority: int,
    active: bool,
    items: list[dict[str, Any]],
) -> dict[str, Any]:
    """Create a template with its items **in one transaction** + the
    ``template.create`` audit entry (TM-5). The items are immutable after
    create (recreate to change).

    A ``kind = closure`` template MUST include a mandatory item with
    ``item_key = customerAcceptance``, else 400
    ``ClosureAcceptanceItemRequired`` — raised before any write, so nothing is
    created, no audit row is written and no event is emitted."""
    _require_closure_acceptance_item(kind, items)
    template_id = str(uuid.uuid4())

    def work(conn: Executor) -> dict[str, Any]:
        conn.execute(_INSERT_TEMPLATE, (template_id, kind, name, priority, active))
        for position, item in enumerate(items):
            item_id = str(uuid.uuid4())
            conn.execute(
                _INSERT_TEMPLATE_ITEM,
                (
                    item_id,
                    template_id,
                    str(item["label"]),
                    bool(item.get("mandatory", False)),
                    item.get("item_key"),
                    item.get("default_owner_user_id"),
                    position,
                ),
            )
        from galaxy_common.audit import write_audit_entry

        write_audit_entry(conn, action="template.create", target=template_id)
        rows = _rows_of(conn.execute(_SELECT_TEMPLATE_BY_ID, (template_id,)))
        template = _row_to_dict(_TEMPLATE_COLUMNS, rows[0])
        template["items"] = _template_items(conn, template_id)
        return template

    return db.transaction(work, provider=provider)


def update_template(
    provider: ConnectionProvider | None,
    *,
    template_id: str,
    name: str,
    active: bool,
) -> dict[str, Any]:
    """Patch the template's ``name``/``active`` (the items are immutable) +
    the ``template.update`` audit entry (TM-5).

    Re-validates the closure invariant against the template's **stored**
    items (revised spec): a ``kind = closure`` template with no mandatory
    ``item_key = customerAcceptance`` item is refused 400
    ``ClosureAcceptanceItemRequired`` — nothing is changed, no audit row is
    written."""

    def work(conn: Executor) -> dict[str, Any]:
        rows = _rows_of(conn.execute(_SELECT_TEMPLATE_BY_ID, (template_id,)))
        if not rows:
            raise domain.not_found("checklist template", template_id)
        current = _row_to_dict(_TEMPLATE_COLUMNS, rows[0])
        _require_closure_acceptance_item(
            str(current["kind"]), _template_items(conn, template_id)
        )
        conn.execute(_UPDATE_TEMPLATE, (name, active, template_id))
        from galaxy_common.audit import write_audit_entry

        write_audit_entry(conn, action="template.update", target=template_id)
        updated_rows = _rows_of(conn.execute(_SELECT_TEMPLATE_BY_ID, (template_id,)))
        template = _row_to_dict(_TEMPLATE_COLUMNS, updated_rows[0])
        template["items"] = _template_items(conn, template_id)
        return template

    return db.transaction(work, provider=provider)


def delete_template(provider: ConnectionProvider | None, *, template_id: str) -> None:
    """Delete a template that has **never been instantiated**; a template with
    project checklists is refused 409 ``TemplateInUse`` (existing instances keep
    their copied items). The ``template.delete`` audit entry is written in the
    same transaction (TM-5)."""

    def work(conn: Executor) -> None:
        count_rows = _rows_of(
            conn.execute(_COUNT_CHECKLISTS_BY_TEMPLATE, (template_id,))
        )
        if count_rows and int(count_rows[0][0]) > 0:
            raise _template_in_use(template_id)
        conn.execute(_DELETE_TEMPLATE_ITEMS, (template_id,))
        conn.execute(_DELETE_TEMPLATE, (template_id,))
        from galaxy_common.audit import write_audit_entry

        write_audit_entry(conn, action="template.delete", target=template_id)

    db.transaction(work, provider=provider)


# --------------------------------------------------------------------------
# Instantiation (the creation transaction; D5)
# --------------------------------------------------------------------------


def _select_default_template(conn: Executor, kind: str) -> dict[str, Any] | None:
    """The default template of a kind: the single active template, or the
    lowest ``priority`` when several are active (``ORDER BY priority ASC`` take
    the first). None when no active template exists."""
    rows = _rows_of(conn.execute(_SELECT_TEMPLATES_BY_KIND, (kind, True)))
    if not rows:
        return None
    return _row_to_dict(_TEMPLATE_COLUMNS, rows[0])


def _instantiate_kind(
    conn: Executor,
    *,
    project_id: str,
    kind: str,
    explicit_template_id: str | None,
) -> None:
    """Find-or-create the project's checklist of one kind + copy the template
    items. A redelivered creation event observes the committed instance (the
    unique index M17 makes a concurrent duplicate a 23505 → the transaction
    boundary retries and the SELECT-first finds the winner)."""
    existing = _rows_of(
        conn.execute(_SELECT_CHECKLIST_BY_PROJECT_KIND, (project_id, kind))
    )
    if existing:
        return  # already instantiated — a no-op (idempotent)

    template: dict[str, Any] | None
    if explicit_template_id is not None:
        rows = _rows_of(conn.execute(_SELECT_TEMPLATE_BY_ID, (explicit_template_id,)))
        if not rows:
            raise domain.not_found("checklist template", explicit_template_id)
        template = _row_to_dict(_TEMPLATE_COLUMNS, rows[0])
        if str(template["kind"]) != kind:
            # An explicit template of the wrong kind (e.g. a closure template
            # passed as handoffTemplateId) addresses nothing for this kind →
            # 404 and the creation transaction does not commit.
            raise domain.not_found(f"{kind} checklist template", explicit_template_id)
    else:
        template = _select_default_template(conn, kind)
    if template is None:
        return  # no active template of the kind → no instance (the gate passes trivially)

    template_id = str(template["id"])
    checklist_id = str(uuid.uuid4())
    conn.execute(_INSERT_CHECKLIST, (checklist_id, project_id, kind, template_id))
    # Copy the items (label, mandatory, item_key, default owner) so template
    # edits never touch instances (D5). Items start ``open`` (the M10 default,
    # set explicitly so the row is faithful without relying on the DDL default).
    for template_item in _template_items(conn, template_id):
        conn.execute(
            _INSERT_ITEM,
            (
                str(uuid.uuid4()),
                checklist_id,
                str(template_item["id"]),
                template_item.get("item_key"),
                str(template_item["label"]),
                bool(template_item.get("mandatory", False)),
                "open",
                template_item.get("default_owner_user_id"),
            ),
        )


def instantiate_checklists(
    conn: Executor,
    *,
    project_id: str,
    handoff_template_id: str | None = None,
    closure_template_id: str | None = None,
) -> None:
    """Instantiate the project's handoff + closure checklists **inside the
    creation transaction** (called by the shared creation service, task 8.1).
    ``conn`` is the caller's open transaction connection."""
    _instantiate_kind(
        conn,
        project_id=project_id,
        kind=KIND_HANDOFF,
        explicit_template_id=handoff_template_id,
    )
    _instantiate_kind(
        conn,
        project_id=project_id,
        kind=KIND_CLOSURE,
        explicit_template_id=closure_template_id,
    )


# --------------------------------------------------------------------------
# Checklist / item reads
# --------------------------------------------------------------------------


def get_checklist(
    provider: ConnectionProvider | None, checklist_id: str
) -> dict[str, Any] | None:
    def work(conn: Executor) -> dict[str, Any] | None:
        rows = _rows_of(conn.execute(_SELECT_CHECKLIST_BY_ID, (checklist_id,)))
        if not rows:
            return None
        return _row_to_dict(_CHECKLIST_COLUMNS, rows[0])

    return db.transaction(work, provider=provider)


def checklist_ids_for_projects(
    provider: ConnectionProvider | None, project_ids: Sequence[str]
) -> list[str]:
    """The ``project_checklist`` ids on a set of customer projects (the PM
    row-filter for the checklist-item collection — resolved through each
    item's checklist's project). An empty input yields an empty list with no
    query."""
    if not project_ids:
        return []

    def work(conn: Executor) -> list[str]:
        rows = _rows_of(
            conn.execute(_SELECT_CHECKLIST_IDS_FOR_PROJECTS, (list(project_ids),))
        )
        return [str(row[0]) for row in rows]

    return db.transaction(work, provider=provider)


def list_checklists(
    provider: ConnectionProvider | None,
    *,
    offset: int,
    limit: int,
    customer_project_id: str | None = None,
    customer_project_ids: Sequence[str] | None = None,
    kind: str | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    fragments: list[str] = []
    params: list[Any] = []
    if customer_project_id is not None:
        fragments.append("customer_project_id = %s")
        params.append(customer_project_id)
    if customer_project_ids is not None:
        fragments.append("customer_project_id = ANY(%s)")
        params.append(list(customer_project_ids))
    if kind is not None:
        fragments.append("kind = %s")
        params.append(kind)
    where = tuple(fragments)
    count_sql = count_from("project_checklist", where=where)
    page_sql = select_from(
        _CHECKLIST_COLUMNS,
        "project_checklist",
        where=where,
        order_by=("created_at ASC",),
        limit_offset=True,
    )

    def work(conn: Executor) -> tuple[int, list[dict[str, Any]]]:
        count_rows = _rows_of(conn.execute(count_sql, tuple(params)))
        total = int(count_rows[0][0]) if count_rows else 0
        rows = _rows_of(conn.execute(page_sql, (*params, limit, offset)))
        return total, [_row_to_dict(_CHECKLIST_COLUMNS, row) for row in rows]

    return db.transaction(work, provider=provider)


def get_checklist_item(
    provider: ConnectionProvider | None, item_id: str
) -> dict[str, Any] | None:
    def work(conn: Executor) -> dict[str, Any] | None:
        rows = _rows_of(conn.execute(_SELECT_ITEM_BY_ID, (item_id,)))
        if not rows:
            return None
        return _row_to_dict(_ITEM_COLUMNS, rows[0])

    return db.transaction(work, provider=provider)


def list_checklist_items(
    provider: ConnectionProvider | None,
    *,
    offset: int,
    limit: int,
    project_checklist_id: str | None = None,
    project_checklist_ids: Sequence[str] | None = None,
    state: str | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    fragments: list[str] = []
    params: list[Any] = []
    if project_checklist_id is not None:
        fragments.append("project_checklist_id = %s")
        params.append(project_checklist_id)
    if project_checklist_ids is not None:
        fragments.append("project_checklist_id = ANY(%s)")
        params.append(list(project_checklist_ids))
    if state is not None:
        fragments.append("state = %s")
        params.append(state)
    where = tuple(fragments)
    count_sql = count_from("project_checklist_item", where=where)
    page_sql = select_from(
        _ITEM_COLUMNS,
        "project_checklist_item",
        where=where,
        order_by=("created_at ASC",),
        limit_offset=True,
    )

    def work(conn: Executor) -> tuple[int, list[dict[str, Any]]]:
        count_rows = _rows_of(conn.execute(count_sql, tuple(params)))
        total = int(count_rows[0][0]) if count_rows else 0
        rows = _rows_of(conn.execute(page_sql, (*params, limit, offset)))
        return total, [_row_to_dict(_ITEM_COLUMNS, row) for row in rows]

    return db.transaction(work, provider=provider)


# --------------------------------------------------------------------------
# Gate counts (D6 — counted inside the gate transaction)
# --------------------------------------------------------------------------


def _checklist_id_for_project_kind(
    conn: Executor, project_id: str, kind: str
) -> str | None:
    rows = _rows_of(conn.execute(_SELECT_CHECKLIST_BY_PROJECT_KIND, (project_id, kind)))
    if not rows:
        return None
    return str(_row_to_dict(_CHECKLIST_COLUMNS, rows[0])["id"])


def count_open_mandatory_items(
    provider: ConnectionProvider | None, *, project_id: str, kind: str
) -> int:
    """The open **mandatory** item count for a project's checklist of one kind
    (the gate input). Counted **inside the gate transaction** by the callers
    (D6) — this helper is the count query."""

    def work(conn: Executor) -> int:
        checklist_id = _checklist_id_for_project_kind(conn, project_id, kind)
        if checklist_id is None:
            return 0  # no checklist of the kind → no open mandatory items
        rows = _rows_of(
            conn.execute(_COUNT_OPEN_MANDATORY, (checklist_id, True, "open"))
        )
        return int(rows[0][0]) if rows else 0

    return db.transaction(work, provider=provider)


def list_open_mandatory_items(
    provider: ConnectionProvider | None, *, project_id: str, kind: str
) -> list[dict[str, Any]]:
    """The open mandatory items (ids + labels) the 409 ``openItems[]`` names."""

    def work(conn: Executor) -> list[dict[str, Any]]:
        checklist_id = _checklist_id_for_project_kind(conn, project_id, kind)
        if checklist_id is None:
            return []
        rows = _rows_of(
            conn.execute(_LIST_OPEN_MANDATORY, (checklist_id, True, "open"))
        )
        return [_row_to_dict(_ITEM_COLUMNS, row) for row in rows]

    return db.transaction(work, provider=provider)


#: The readiness-gate refusal reasons (design › Error model).
GATE_OPEN_MANDATORY_CHECKLIST_ITEMS = "OpenMandatoryChecklistItems"
GATE_OPEN_MANDATORY_CLOSURE_ITEMS = "OpenMandatoryClosureItems"


def _no_closure_checklist() -> TmfApiError:
    """Closure gate step 1: the project has no closure checklist."""
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT,
        reason="NoClosureChecklist",
        message="Closure refused: the project has no closure checklist",
    )


def _missing_customer_acceptance() -> TmfApiError:
    """Closure gate step 3: no captured customer-acceptance record exists."""
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT,
        reason="MissingCustomerAcceptance",
        message=(
            "Closure refused: no captured customer acceptance record exists for the project"
        ),
    )


def _closure_open_items_conflict(open_items: list[dict[str, Any]]) -> TmfApiError:
    """Closure gate step 2: the 409 ``OpenMandatoryClosureItems`` refusal —
    ``openItems[]`` (id, label, mandatory) names each open mandatory item and
    the message names them too. No event is published for a rejected close."""
    names = ", ".join(f"{item['id']} ({item['label']})" for item in open_items)
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT,
        reason=GATE_OPEN_MANDATORY_CLOSURE_ITEMS,
        message=f"Closure refused: open mandatory closure items: {names}",
        extra={
            "openItems": [
                {"id": str(item["id"]), "label": item["label"], "mandatory": True}
                for item in open_items
            ]
        },
    )


def _closure_open_items(conn: Executor, checklist_id: str) -> list[dict[str, Any]]:
    rows = _rows_of(conn.execute(_LIST_OPEN_MANDATORY, (checklist_id, True, "open")))
    return [_row_to_dict(_ITEM_COLUMNS, row) for row in rows]


def mark_ready_for_execution(
    provider: ConnectionProvider | None, *, project_id: str
) -> dict[str, Any]:
    """The **readiness gate** (D6): one transaction — load the project (404),
    the uniform closed-project guard, then count the open **mandatory handoff**
    items **inside the gate transaction** (no check-then-act window).

    - Open mandatory items → 409 ``OpenMandatoryChecklistItems`` naming each
      (``openItems[]``); the readiness state is unchanged and **no event** is
      published (a rejected command publishes nothing).
    - None open → ``execution_readiness = 'ready'``, commit. Open **optional**
      items never block.
    - Re-running after ready is an **idempotent 200** (the gate only refuses).
    """

    def work(conn: Executor) -> dict[str, Any]:
        project = repository.get_project_by_id(conn, project_id)
        if project is None:
            raise domain.not_found("customer project", project_id)
        assignment_domain.ensure_project_open(project)
        if str(project.get("execution_readiness")) == "ready":
            return project  # idempotent — the gate only refuses
        checklist_id = _checklist_id_for_project_kind(conn, project_id, KIND_HANDOFF)
        open_items: list[dict[str, Any]] = []
        if checklist_id is not None:
            rows = _rows_of(
                conn.execute(_LIST_OPEN_MANDATORY, (checklist_id, True, "open"))
            )
            open_items = [_row_to_dict(_ITEM_COLUMNS, row) for row in rows]
        if open_items:
            raise _gate_conflict(GATE_OPEN_MANDATORY_CHECKLIST_ITEMS, open_items)
        conn.execute(_SET_READY, (project_id,))
        updated = repository.get_project_by_id(conn, project_id)
        assert updated is not None  # pragma: no cover
        return updated

    return db.transaction(work, provider=provider)


def gate_closure_open_items(conn: Executor, *, project_id: str) -> list[dict[str, Any]]:
    """The open mandatory **closure** items the delivered close transition
    (``PATCH state → closed``) refuses with 409 ``OpenMandatoryClosureItems``.
    Called **inside the close transaction** (D6 — count inside the gate
    transaction); the caller raises the 409 when non-empty."""
    checklist_id = _checklist_id_for_project_kind(conn, project_id, KIND_CLOSURE)
    if checklist_id is None:
        return []
    return _closure_open_items(conn, checklist_id)


def ensure_closure_gate(conn: Executor, *, project_id: str) -> None:
    """The closure gate (revised spec, D6) — evaluated **inside the close
    transaction** in the pinned order:

    1. no closure checklist → 409 ``NoClosureChecklist``;
    2. any open mandatory closure item → 409 ``OpenMandatoryClosureItems``
       with ``openItems[]`` naming each (id, label, mandatory) and a message
       naming them;
    3. no captured customer-acceptance record (``project_customer_acceptance``
       row for the project) → 409 ``MissingCustomerAcceptance`` naming the
       missing customer acceptance.

    Passing the gate returns ``None``; the caller proceeds with the delivered
    state transition and its delivered ``CustomerProjectStateChangeEvent``.
    A refusal raises inside the transaction, rolling it back: the project
    stays ``active`` and no event is published."""
    checklist_id = _checklist_id_for_project_kind(conn, project_id, KIND_CLOSURE)
    if checklist_id is None:
        raise _no_closure_checklist()
    open_items = _closure_open_items(conn, checklist_id)
    if open_items:
        raise _closure_open_items_conflict(open_items)
    acceptance_rows = _rows_of(
        conn.execute(_SELECT_ACCEPTANCE_BY_PROJECT, (project_id,))
    )
    if not acceptance_rows:
        raise _missing_customer_acceptance()


# --------------------------------------------------------------------------
# Completion + acceptance capture (D7)
# --------------------------------------------------------------------------


def complete_checklist_item(
    provider: ConnectionProvider | None,
    *,
    item_id: str,
    actor: str,
    evidence_reference: str | None = None,
) -> tuple[dict[str, Any], list[OutboxRow]]:
    """Complete an open checklist item (conditional ``open → complete``).

    - A real completion (1 row) records the actor + timestamp and publishes
      exactly one ``ProjectChecklistStateChangeEvent`` (subject = the
      checklist). For the reserved ``customerAcceptance`` item of a **closure**
      checklist it also INSERTs the immutable acceptance row **in the same
      transaction** (D7) — the only creation path; a handoff item carrying the
      same ``item_key`` is an ordinary item and captures nothing.
    - An already-complete **non-acceptance** item (0 rows) is an **idempotent
      200 no-op** (no second event).
    - The closure ``customerAcceptance`` item is special: its acceptance is an
      immutable archive, so completing it again once the record exists (a
      different ``Idempotency-Key``) is 409 ``ImmutableRecord`` — the pre-check
      below catches the common case; the transaction-boundary backstop maps the
      concurrent-race 23505 (the acceptance's unique index M21 is the only
      unique constraint in this transaction).
    """

    def work(conn: Executor) -> tuple[dict[str, Any], list[OutboxRow]]:
        item_rows = _rows_of(conn.execute(_SELECT_ITEM_BY_ID, (item_id,)))
        if not item_rows:
            raise domain.not_found("checklist item", item_id)
        item = _row_to_dict(_ITEM_COLUMNS, item_rows[0])
        checklist_id = str(item["project_checklist_id"])
        checklist_rows = _rows_of(
            conn.execute(_SELECT_CHECKLIST_BY_ID, (checklist_id,))
        )
        if not checklist_rows:  # pragma: no cover — the item references it
            raise domain.not_found("checklist", checklist_id)
        checklist = _row_to_dict(_CHECKLIST_COLUMNS, checklist_rows[0])
        project_id = str(checklist["customer_project_id"])
        kind = str(checklist["kind"])
        # The reserved acceptance item exists only on a closure checklist (the
        # closure template invariant enforces it, task 4.8); a handoff item
        # carrying the same key is an ordinary item and never captures (D7).
        is_acceptance_item = (
            kind == KIND_CLOSURE
            and item.get("item_key") == CUSTOMER_ACCEPTANCE_ITEM_KEY
        )

        # The acceptance pre-check (the common "completed twice with a different
        # key" case): the immutable record already exists → 409, before any
        # write. (D7 — the acceptance is captured once and never overwritten.)
        if is_acceptance_item:
            existing = _rows_of(
                conn.execute(_SELECT_ACCEPTANCE_BY_PROJECT, (project_id,))
            )
            if existing:
                raise _immutable_record()

        now = datetime.now(UTC)
        rowcount = _rowcount_of(conn.execute(_COMPLETE_ITEM, (actor, now, item_id)))

        if rowcount == 0:
            # Already complete. A non-acceptance item is the idempotent 200
            # no-op (no second event); an acceptance item reaches here only in
            # the impossible "complete but never captured" state — also a no-op.
            updated = _row_to_dict(
                _ITEM_COLUMNS,
                _rows_of(conn.execute(_SELECT_ITEM_BY_ID, (item_id,)))[0],
            )
            return updated, []

        outbox: list[OutboxRow] = []
        if is_acceptance_item:
            # The acceptance capture — same transaction as the completion (D7).
            # The pre-check passed, so this INSERT succeeds barring a concurrent
            # completion; the race's 23505 is mapped at the transaction boundary.
            conn.execute(
                _INSERT_ACCEPTANCE,
                (str(uuid.uuid4()), project_id, actor, now, evidence_reference),
            )
        outbox.append(
            events.write_checklist_state_change_event(
                conn,
                checklist_id=checklist_id,
                project_id=project_id,
                kind=kind,
                item_id=item_id,
                completed_by_user_id=actor,
                completed_at=now,
            )
        )
        updated = _row_to_dict(
            _ITEM_COLUMNS, _rows_of(conn.execute(_SELECT_ITEM_BY_ID, (item_id,)))[0]
        )
        return updated, outbox

    try:
        return db.transaction(work, provider=provider)
    except psycopg.errors.UniqueViolation as exc:
        # The only unique constraint in this transaction is the acceptance's
        # (M21) — a concurrent completion captured the immutable record first.
        raise _immutable_record() from exc


# --------------------------------------------------------------------------
# Acceptance reads (immutable; retrievable after closure)
# --------------------------------------------------------------------------


def get_acceptance(
    provider: ConnectionProvider | None, acceptance_id: str
) -> dict[str, Any] | None:
    def work(conn: Executor) -> dict[str, Any] | None:
        rows = _rows_of(conn.execute(_SELECT_ACCEPTANCE_BY_ID, (acceptance_id,)))
        if not rows:
            return None
        return _row_to_dict(_ACCEPTANCE_COLUMNS, rows[0])

    return db.transaction(work, provider=provider)


def list_acceptances(
    provider: ConnectionProvider | None,
    *,
    offset: int,
    limit: int,
    customer_project_id: str | None = None,
    customer_project_ids: Sequence[str] | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """The acceptance collection. ``customer_project_ids`` = the PM's assigned
    project ids (the row-filter: ``customer_project_id = ANY(%s)``)."""
    fragments: list[str] = []
    params: list[Any] = []
    if customer_project_id is not None:
        fragments.append("customer_project_id = %s")
        params.append(customer_project_id)
    if customer_project_ids is not None:
        fragments.append("customer_project_id = ANY(%s)")
        params.append(list(customer_project_ids))
    where = tuple(fragments)
    count_sql = count_from("project_customer_acceptance", where=where)
    page_sql = select_from(
        _ACCEPTANCE_COLUMNS,
        "project_customer_acceptance",
        where=where,
        order_by=("accepted_at ASC",),
        limit_offset=True,
    )

    def work(conn: Executor) -> tuple[int, list[dict[str, Any]]]:
        count_rows = _rows_of(conn.execute(count_sql, tuple(params)))
        total = int(count_rows[0][0]) if count_rows else 0
        rows = _rows_of(conn.execute(page_sql, (*params, limit, offset)))
        return total, [_row_to_dict(_ACCEPTANCE_COLUMNS, row) for row in rows]

    return db.transaction(work, provider=provider)
