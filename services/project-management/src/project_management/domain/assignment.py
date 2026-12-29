"""``domain.assignment`` — the ownership core and rule-based auto-assignment
(add-pm-assignment-and-checklists, tasks 4.1–4.3; design › Workflows).

The ownership commands (claim / assign / transfer) run as **one small DSQL
transaction** each, with the conditional ``UPDATE … WHERE`` clause **is** the
invariant (D1): a forged or stale claim cannot overwrite an owner (the WHERE
clause rejects it), and OCC serialization prevents lost updates. Every mode
writes its ``project_assignment_history`` row **and** the
``CustomerProjectAssignmentChangeEvent`` outbox row **in the same transaction**
as the conditional update (D10); a rejected command rolls back and publishes
nothing.

The rule path (``apply_assignment_rules``) is **fail-safe** (D3): it runs
**after** the creation transaction commits, and any failure (no match, invalid
target, directory outage, OCC exhaustion) leaves the project unassigned and
emits the ``assignment_rule_skipped`` metric — assignment never blocks or rolls
back project creation.

All SQL is parameterized (``%s``-bound); identifiers are fixed literals. The
identity-directory reads (TM-2 coverage guard, rule target validation) go
through :mod:`galaxy_common.directory` — the sanctioned decision-time mirror
pattern (ADR-0024), never a read-forward API call.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from aws_lambda_powertools import Metrics
from galaxy_common import db
from galaxy_common.db import (
    ConnectionProvider,
    Executor,
    _rows_of,
    count_from,
    select_from,
)
from galaxy_common.directory import covers_customer, is_active_project_manager
from galaxy_common.events import OutboxRow
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from project_management import domain, events

_logger = logging.getLogger(__name__)
#: The component's metrics instance (the consumer.py pattern) — the
#: ``assignment_rule_skipped`` metric lands in the POWERTOOLS_METRICS_NAMESPACE.
_metrics = Metrics()

__all__ = [
    "apply_assignment_rules",
    "assign_project",
    "claim_project",
    "count_unassigned_projects",
    "create_rule",
    "delete_rule",
    "get_rule",
    "list_active_rules",
    "list_rules",
    "list_unassigned_projects",
    "transfer_project",
    "update_rule",
    "validate_assignment_target",
]

#: The assignment modes (project_assignment_history.mode / the event's mode).
MODE_CLAIM = "claim"
MODE_ASSIGN = "assign"
MODE_TRANSFER = "transfer"
MODE_RULE = "rule"

#: The five ``assignment_rule_skipped`` reason dimensions (design ›
#: Configuration; threat-model S7).
SKIP_NO_RULE_MATCH = "noRuleMatch"
SKIP_TARGET_NOT_ACTIVE_PM = "targetNotActivePm"
SKIP_TARGET_NOT_COVERING = "targetNotCovering"
SKIP_TARGET_LOOKUP_FAILED = "targetLookupFailed"
SKIP_ASSIGNMENT_CONFLICT = "assignmentConflict"

_PROJECT_COLUMNS = (
    "id",
    "customer_external_id",
    "name",
    "description",
    "state",
    "source",
    "created_at",
    "updated_at",
    "owner_user_id",
    "execution_readiness",
)
_SELECT_PROJECT_BY_ID = select_from(
    _PROJECT_COLUMNS, "project_customer_project", where=("id = %s",)
)

#: The unassigned queue (FIFO by created_at; the partial index M12 serves it).
_UNASSIGNED_WHERE = ("owner_user_id IS NULL",)
_SELECT_UNASSIGNED = select_from(
    _PROJECT_COLUMNS,
    "project_customer_project",
    where=_UNASSIGNED_WHERE,
    order_by=("created_at ASC",),
    limit_offset=True,
)
_COUNT_UNASSIGNED = count_from("project_customer_project", where=_UNASSIGNED_WHERE)

#: The conditional ownership updates — the WHERE clause **is** the invariant
#: (D1). Claim: only an unassigned project. Assign/transfer: an active project
#: whose owner is still the ``previousOwner`` read in-txn (or unassigned).
_CLAIM_UPDATE = (
    "UPDATE project_customer_project SET owner_user_id = %s, updated_at = now() "
    "WHERE id = %s AND owner_user_id IS NULL"
)
_ASSIGN_UPDATE = (
    "UPDATE project_customer_project SET owner_user_id = %s, updated_at = now() "
    "WHERE id = %s AND state = 'active' "
    "AND (owner_user_id IS NULL OR owner_user_id = %s)"
)

_INSERT_HISTORY = (
    "INSERT INTO project_assignment_history "
    "(customer_project_id, previous_owner_user_id, owner_user_id, mode, "
    "actor_user_id, acted_at) VALUES (%s, %s, %s, %s, %s, %s)"
)

_RULE_COLUMNS = (
    "id",
    "priority",
    "customer_external_id",
    "target_user_id",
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
    "(id, priority, customer_external_id, target_user_id, active) "
    "VALUES (%s, %s, %s, %s, %s)"
)
_UPDATE_RULE = (
    "UPDATE project_assignment_rule SET priority = %s, customer_external_id = %s, "
    "target_user_id = %s, active = %s, updated_at = now() WHERE id = %s"
)
_DELETE_RULE = "DELETE FROM project_assignment_rule WHERE id = %s"


# --------------------------------------------------------------------------
# Error helpers (the design › Error model reasons)
# --------------------------------------------------------------------------


def _already_claimed(project_id: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT,
        reason="AlreadyClaimed",
        message=f"Project {project_id} is already owned",
    )


def _state_conflict(message: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT, reason="StateConflict", message=message
    )


def _project_closed(project_id: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT,
        reason="ProjectClosed",
        message=f"Project {project_id} is closed and cannot be modified",
    )


def _invalid_target(message: str) -> TmfApiError:
    return TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidTarget", message=message)


def _service_unavailable(message: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="ServiceUnavailable",
        message=message,
    )


def _rowcount_of(result: Any) -> int:
    rowcount = getattr(result, "rowcount", None)
    return rowcount if isinstance(rowcount, int) else 0


def _row_to_dict(columns: Sequence[str], row: Sequence[Any]) -> dict[str, Any]:
    return dict(zip(columns, row, strict=True))


def _get_project(conn: Executor, project_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_PROJECT_BY_ID, (project_id,)))
    if not rows:
        return None
    return _row_to_dict(_PROJECT_COLUMNS, rows[0])


def ensure_project_open(row: dict[str, Any]) -> None:
    """The uniform closed-project precondition (D6): a closed project rejects
    **every** mutation with 409 ``ProjectClosed``. Applied after authorization
    on every mutation path (the handler's early check and the domain service's
    in-txn re-check share this one helper)."""
    if str(row.get("state")) == "closed":
        raise _project_closed(str(row["id"]))


# --------------------------------------------------------------------------
# The unassigned queue (4.1)
# --------------------------------------------------------------------------


def list_unassigned_projects(
    provider: ConnectionProvider | None, *, offset: int, limit: int
) -> tuple[int, list[dict[str, Any]]]:
    """The owner-less claim pool, FIFO by ``created_at`` (M12's partial index
    serves it). Returns ``(total, page)`` for the TMF630 paging headers."""

    def work(conn: Executor) -> tuple[int, list[dict[str, Any]]]:
        count_rows = _rows_of(conn.execute(_COUNT_UNASSIGNED))
        total = int(count_rows[0][0]) if count_rows else 0
        rows = _rows_of(conn.execute(_SELECT_UNASSIGNED, (limit, offset)))
        return total, [_row_to_dict(_PROJECT_COLUMNS, row) for row in rows]

    return db.transaction(work, provider=provider)


def count_unassigned_projects(provider: ConnectionProvider | None) -> int:
    def work(conn: Executor) -> int:
        rows = _rows_of(conn.execute(_COUNT_UNASSIGNED))
        return int(rows[0][0]) if rows else 0

    return db.transaction(work, provider=provider)


# --------------------------------------------------------------------------
# The ownership commands (4.1) — claim / assign / transfer
# --------------------------------------------------------------------------


def _write_assignment(
    conn: Executor,
    *,
    row: dict[str, Any],
    previous_owner: str | None,
    owner: str,
    mode: str,
    actor: str,
    now: datetime,
    order_id: str | None,
) -> OutboxRow:
    """The history row + the assignment event outbox row, in the caller's open
    transaction (D1/D10)."""
    conn.execute(
        _INSERT_HISTORY,
        (
            str(row["id"]),
            previous_owner,
            owner,
            mode,
            actor,
            now,
        ),
    )
    return events.write_project_assignment_change_event(
        conn,
        project_id=str(row["id"]),
        customer_external_id=str(row["customer_external_id"]),
        previous_owner_user_id=previous_owner,
        owner_user_id=owner,
        mode=mode,
        actor_user_id=actor,
        assigned_at=now,
        order_id=order_id,
    )


def _run_mode(
    provider: ConnectionProvider | None,
    *,
    project_id: str,
    target_owner: str,
    mode: str,
    actor: str,
    previous_owner: str | None,
    unassigned_only: bool,
    order_id: str | None,
) -> tuple[dict[str, Any], list[OutboxRow]]:
    """The shared conditional-assignment transaction.

    ``unassigned_only`` (claim): ``WHERE owner_user_id IS NULL`` — the loser
    re-reads and gets 409 ``AlreadyClaimed``. Otherwise (assign/transfer):
    ``WHERE state='active' AND (owner IS NULL OR owner = previousOwner)`` — a
    conflict re-evaluates to 409 ``StateConflict``. The winner writes its
    history row + the assignment event in the same transaction."""

    def work(conn: Executor) -> tuple[dict[str, Any], list[OutboxRow]]:
        row = _get_project(conn, project_id)
        if row is None:
            raise domain.not_found("customer project", project_id)
        ensure_project_open(row)
        now = datetime.now(UTC)
        if unassigned_only:
            rowcount = _rowcount_of(
                conn.execute(_CLAIM_UPDATE, (target_owner, project_id))
            )
        else:
            rowcount = _rowcount_of(
                conn.execute(_ASSIGN_UPDATE, (target_owner, project_id, previous_owner))
            )
        if rowcount == 0:
            reloaded = _get_project(conn, project_id)
            if reloaded is None:  # pragma: no cover — loaded above
                raise domain.not_found("customer project", project_id)
            if unassigned_only:
                # The claim lost the race: the owner is set now.
                raise _already_claimed(project_id)
            raise _state_conflict(
                f"project {project_id} ownership changed concurrently; re-submit"
            )
        outbox = _write_assignment(
            conn,
            row=row,
            previous_owner=previous_owner,
            owner=target_owner,
            mode=mode,
            actor=actor,
            now=now,
            order_id=order_id,
        )
        updated = _get_project(conn, project_id)
        assert updated is not None  # pragma: no cover — just updated
        return updated, [outbox]

    return db.transaction(work, provider=provider)


def claim_project(
    provider: ConnectionProvider | None,
    *,
    project_id: str,
    actor: str,
    order_id: str | None = None,
) -> tuple[dict[str, Any], list[OutboxRow]]:
    """Claim an unassigned project for the caller (mode ``claim``). The
    conditional ``UPDATE … WHERE owner_user_id IS NULL`` is the invariant:
    concurrent claims resolve to exactly one winner; the loser re-reads and
    gets 409 ``AlreadyClaimed``."""
    return _run_mode(
        provider,
        project_id=project_id,
        target_owner=actor,
        mode=MODE_CLAIM,
        actor=actor,
        previous_owner=None,
        unassigned_only=True,
        order_id=order_id,
    )


def assign_project(
    provider: ConnectionProvider | None,
    *,
    project_id: str,
    target_owner: str,
    actor: str,
    previous_owner: str | None,
    order_id: str | None = None,
) -> tuple[dict[str, Any], list[OutboxRow]]:
    """Manually assign a project to ``target_owner`` (mode ``assign``). The
    ``previousOwner`` read is carried in-txn; a conflict re-evaluates to 409
    ``StateConflict``."""
    return _run_mode(
        provider,
        project_id=project_id,
        target_owner=target_owner,
        mode=MODE_ASSIGN,
        actor=actor,
        previous_owner=previous_owner,
        unassigned_only=False,
        order_id=order_id,
    )


def transfer_project(
    provider: ConnectionProvider | None,
    *,
    project_id: str,
    target_owner: str,
    actor: str,
    previous_owner: str | None,
    order_id: str | None = None,
) -> tuple[dict[str, Any], list[OutboxRow]]:
    """Transfer an owned project to ``target_owner`` (mode ``transfer``)."""
    return _run_mode(
        provider,
        project_id=project_id,
        target_owner=target_owner,
        mode=MODE_TRANSFER,
        actor=actor,
        previous_owner=previous_owner,
        unassigned_only=False,
        order_id=order_id,
    )


# --------------------------------------------------------------------------
# The target customer-coverage guard (4.2, TM-2 OPTION A)
# --------------------------------------------------------------------------


def validate_assignment_target(
    provider: ConnectionProvider | None,
    *,
    user_id: str,
    customer_external_id: str,
) -> None:
    """The TM-2 coverage guard: the user must be an **active project manager**
    holding a customer assignment **covering** the project's customer — else
    400 ``InvalidTarget`` (the owner is unchanged).

    Fail direction (design › Error model › Downstream mapping): when the
    identity directory itself is unreachable, the **manual** path fails closed
    with 503 ``ServiceUnavailable`` (never assigns unvalidated). A successful
    lookup that finds the target not-active / not-covering is the 400."""
    try:
        is_pm = is_active_project_manager(user_id, provider=provider)
        covers = covers_customer(user_id, customer_external_id, provider=provider)
    except TmfApiError:
        raise
    except Exception as exc:  # directory unreachable → fail closed
        raise _service_unavailable(
            "The identity directory is unreachable; the assignment target "
            "cannot be validated"
        ) from exc
    if not is_pm:
        raise _invalid_target(f"User '{user_id}' is not an active project manager")
    if not covers:
        raise _invalid_target(
            f"User '{user_id}' does not cover customer '{customer_external_id}'"
        )


# --------------------------------------------------------------------------
# Rule-based automatic assignment (4.3, D3 — fail-safe, post-commit)
# --------------------------------------------------------------------------


def list_active_rules(provider: ConnectionProvider | None) -> list[dict[str, Any]]:
    """The active rules in configured order (``priority`` ascending; the unique
    priority is the deterministic first-match order)."""

    def work(conn: Executor) -> list[dict[str, Any]]:
        rows = _rows_of(conn.execute(_SELECT_ACTIVE_RULES, (True,)))
        return [_row_to_dict(_RULE_COLUMNS, row) for row in rows]

    return db.transaction(work, provider=provider)


def _emit_rule_skipped(
    reason: str, *, customer: str | None, project_id: str, error_type: str | None = None
) -> None:
    """The ``assignment_rule_skipped`` CloudWatch metric (the fail-safe's
    visible signal — the unassigned queue is the recovery path; no alarm by
    design, #17 owns paging). The ``reason`` dimension is one of the five
    pinned values (design › Configuration); ``error_type`` carries the failure
    class on the lookup/conflict dimensions (ids and states only — never the
    exception text, AGENTS.md §8.5)."""
    _metrics.add_dimension("reason", reason)
    _metrics.add_metric("assignment_rule_skipped", "Count", 1)
    _logger.warning(
        "rule-based assignment skipped; the project stays unassigned",
        extra={
            "reason": reason,
            "customer": customer,
            "project_id": project_id,
            "error_type": error_type,
        },
    )


def apply_assignment_rules(
    provider: ConnectionProvider | None,
    *,
    project_id: str,
    customer_external_id: str,
    order_id: str | None = None,
) -> bool:
    """Evaluate the rules for a freshly created project and, on a first match
    with a valid target, conditionally assign it (mode ``rule``).

    **Fail-safe** (D3): runs **after** the creation transaction commits. Any
    failure — no match, target deactivated/non-PM, target not covering the
    rule's customer, directory lookup error, OCC exhaustion — logs + emits the
    ``assignment_rule_skipped`` metric with the reason dimension and leaves the
    project **unassigned** (the queue is the recovery path). It never raises
    into the caller and never blocks creation. Returns True when the project
    was assigned, False otherwise.
    """
    try:
        rules = list_active_rules(provider)
    except Exception as exc:  # noqa: BLE001 — rule read failure → fail safe
        _emit_rule_skipped(
            SKIP_TARGET_LOOKUP_FAILED,
            customer=customer_external_id,
            project_id=project_id,
            error_type=type(exc).__name__,
        )
        return False

    matched = next(
        (
            rule
            for rule in rules
            if str(rule["customer_external_id"]) == customer_external_id
        ),
        None,
    )
    if matched is None:
        _emit_rule_skipped(
            SKIP_NO_RULE_MATCH, customer=customer_external_id, project_id=project_id
        )
        return False

    target_user_id = str(matched["target_user_id"])
    # Validate the target: active PM AND covering the matched rule's customer
    # (TM-2 — the rule target must be able to read and manage the project it
    # receives). The rule path fails SAFE to unassigned (never 503).
    try:
        is_pm = is_active_project_manager(target_user_id, provider=provider)
        covers = covers_customer(
            target_user_id, customer_external_id, provider=provider
        )
    except Exception as exc:  # noqa: BLE001 — directory outage → fail safe
        _emit_rule_skipped(
            SKIP_TARGET_LOOKUP_FAILED,
            customer=customer_external_id,
            project_id=project_id,
            error_type=type(exc).__name__,
        )
        return False
    if not is_pm:
        _emit_rule_skipped(
            SKIP_TARGET_NOT_ACTIVE_PM,
            customer=customer_external_id,
            project_id=project_id,
        )
        return False
    if not covers:
        _emit_rule_skipped(
            SKIP_TARGET_NOT_COVERING,
            customer=customer_external_id,
            project_id=project_id,
        )
        return False

    # Txn 2: the conditional assign (mode rule, owner IS NULL) + history +
    # event. A conflict (the project was claimed/assigned concurrently) fails
    # safe to unassigned.
    try:
        _updated, outbox_rows = _run_mode(
            provider,
            project_id=project_id,
            target_owner=target_user_id,
            mode=MODE_RULE,
            actor=target_user_id,  # the rule is the actor (no human caller)
            previous_owner=None,
            unassigned_only=True,
            order_id=order_id,
        )
    except Exception as exc:  # noqa: BLE001 — OCC exhaustion / conflict → fail safe
        _emit_rule_skipped(
            SKIP_ASSIGNMENT_CONFLICT,
            customer=customer_external_id,
            project_id=project_id,
            error_type=type(exc).__name__,
        )
        return False
    # Txn 2 committed (design D3 / Flow 2): publish the
    # CustomerProjectAssignmentChangeEvent now (publish-after-commit). The
    # publish tail already absorbs hub failures and leaves the row for the hub
    # sweeper; wrap it anyway so an unexpected publish error can never fail the
    # creation (fail-safe, D3).
    try:
        events.publish_rows(outbox_rows, provider=provider)
    except Exception as exc:  # noqa: BLE001 — publish failure never blocks creation
        _logger.warning(
            "assignment event publish failed; the outbox sweeper will recover it",
            extra={"project_id": project_id, "error_type": type(exc).__name__},
        )
    return True


# --------------------------------------------------------------------------
# Rule CRUD (the configuration surface; 6.3 handlers call these)
# --------------------------------------------------------------------------


def get_rule(
    provider: ConnectionProvider | None, rule_id: str
) -> dict[str, Any] | None:
    def work(conn: Executor) -> dict[str, Any] | None:
        rows = _rows_of(conn.execute(_SELECT_RULE_BY_ID, (rule_id,)))
        if not rows:
            return None
        return _row_to_dict(_RULE_COLUMNS, rows[0])

    return db.transaction(work, provider=provider)


def list_rules(
    provider: ConnectionProvider | None,
    *,
    offset: int,
    limit: int,
    active: bool | None = None,
    customer_external_id: str | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    fragments: list[str] = []
    params: list[Any] = []
    if active is not None:
        fragments.append("active = %s")
        params.append(active)
    if customer_external_id is not None:
        fragments.append("customer_external_id = %s")
        params.append(customer_external_id)
    where = tuple(fragments)
    count_sql = count_from("project_assignment_rule", where=where)
    page_sql = select_from(
        _RULE_COLUMNS,
        "project_assignment_rule",
        where=where,
        order_by=("priority ASC",),
        limit_offset=True,
    )

    def work(conn: Executor) -> tuple[int, list[dict[str, Any]]]:
        count_rows = _rows_of(conn.execute(count_sql, tuple(params)))
        total = int(count_rows[0][0]) if count_rows else 0
        rows = _rows_of(conn.execute(page_sql, (*params, limit, offset)))
        return total, [_row_to_dict(_RULE_COLUMNS, row) for row in rows]

    return db.transaction(work, provider=provider)


def create_rule(
    provider: ConnectionProvider | None,
    *,
    priority: int,
    customer_external_id: str,
    target_user_id: str,
    active: bool,
    actor: str,
) -> dict[str, Any]:
    """Create a rule + its ``rule.create`` audit entry **in the same
    transaction** (TM-5). A duplicate ``priority`` raises ``UniqueViolation``
    (the unique constraint) → the handler maps it to 409."""
    rule_id = str(uuid.uuid4())

    def work(conn: Executor) -> dict[str, Any]:
        conn.execute(
            _INSERT_RULE,
            (rule_id, priority, customer_external_id, target_user_id, active),
        )
        from galaxy_common.audit import write_audit_entry

        write_audit_entry(conn, action="rule.create", target=rule_id)
        rows = _rows_of(conn.execute(_SELECT_RULE_BY_ID, (rule_id,)))
        return _row_to_dict(_RULE_COLUMNS, rows[0])

    return db.transaction(work, provider=provider)


def update_rule(
    provider: ConnectionProvider | None,
    *,
    rule_id: str,
    priority: int,
    customer_external_id: str,
    target_user_id: str,
    active: bool,
) -> dict[str, Any]:
    def work(conn: Executor) -> dict[str, Any]:
        conn.execute(
            _UPDATE_RULE,
            (priority, customer_external_id, target_user_id, active, rule_id),
        )
        from galaxy_common.audit import write_audit_entry

        write_audit_entry(conn, action="rule.update", target=rule_id)
        rows = _rows_of(conn.execute(_SELECT_RULE_BY_ID, (rule_id,)))
        return _row_to_dict(_RULE_COLUMNS, rows[0])

    return db.transaction(work, provider=provider)


def delete_rule(provider: ConnectionProvider | None, *, rule_id: str) -> None:
    def work(conn: Executor) -> None:
        conn.execute(_DELETE_RULE, (rule_id,))
        from galaxy_common.audit import write_audit_entry

        write_audit_entry(conn, action="rule.delete", target=rule_id)

    db.transaction(work, provider=provider)
