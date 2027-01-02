"""``domain.assignment`` — the ownership core and rule-based auto-assignment
(assign-projects-through-user-groups task 4.2; design › Workflows, D2, D3, D4,
D6, D8).

One owner at a time: a project is owned by nobody, a user group or a person.
The ownership commands (claim / assign / transfer) run as **one small DSQL
transaction** each, with the conditional ``UPDATE … WHERE`` clause **is** the
invariant (D1/D2): a forged or stale command cannot overwrite an owner, and
OCC serialization prevents lost updates. Every mode writes its
``project_assignment_history`` row **and** the
``CustomerProjectAssignmentChangeEvent`` outbox row **in the same transaction**
as the conditional update (D10); the response owner label is read on the same
connection inside that transaction (``display_names``/``group_names`` — a
directory failure rolls the transaction back to 503). A rejected command rolls
back and publishes nothing. The returned row carries ``owner_display_name``
and ``owner_group_name`` keys for the caller's resource mapping.

**Row-derived authorization inputs (D4):** :func:`claim_authorization`,
:func:`assignment_authorization` and :func:`group_read_authorization` resolve
the opt-in Cedar context from the loaded row — ``member_group_ids`` once per
request (reused as the claim SQL ``ANY(%s)`` bind), the caller's
``group_authority_scope`` and the target's ``target_user_groups`` only for a
group-owned assignment, and **zero** group-scope directory reads for
non-opt-in callers (unassigned / person-owned rows, a group target, reads).

**The rule path** (``apply_assignment_rules``) is **fail-safe** (D3): it runs
**after** the creation transaction commits, and any failure (no match, invalid
target, missing group, directory outage, OCC exhaustion) leaves the project
unassigned and emits the ``assignment_rule_skipped`` metric — assignment never
blocks or rolls back project creation. A group target checks existence only
(no membership or coverage test) and records the rule id as the actor.

All SQL is parameterized (``%s``-bound) and comes from the 4.1 repository
constants. The identity-directory reads go through :mod:`galaxy_common.directory`
— the sanctioned decision-time mirror pattern (ADR-0024), never a read-forward
API call.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from aws_lambda_powertools import Metrics
from galaxy_common import db
from galaxy_common.db import (
    ConnectionProvider,
    Executor,
    _rows_of,
    select_from,
)
from galaxy_common.directory import (
    covers_customer,
    display_names,
    escape_like,
    group_authority_scope,
    group_exists,
    group_exists_in,
    group_names,
    group_names_for_users,
    is_active_project_manager,
    is_active_user,
    member_group_ids,
    target_user_group_ids,
)
from galaxy_common.events import OutboxRow
from galaxy_common.policy import PolicyClient, authorize
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from project_management import domain, events, repository

_logger = logging.getLogger(__name__)
#: The component's metrics instance (the consumer.py pattern) — the
#: ``assignment_rule_skipped`` metric lands in the POWERTOOLS_METRICS_NAMESPACE.
_metrics = Metrics()

__all__ = [
    "MODE_ASSIGN",
    "MODE_CLAIM",
    "MODE_RULE",
    "MODE_TRANSFER",
    "SKIP_ASSIGNMENT_CONFLICT",
    "SKIP_NO_RULE_MATCH",
    "SKIP_TARGET_GROUP_MISSING",
    "SKIP_TARGET_LOOKUP_FAILED",
    "SKIP_TARGET_NOT_ACTIVE_PM",
    "SKIP_TARGET_NOT_COVERING",
    "AssignmentAuthorization",
    "ClaimAuthorization",
    "GroupScope",
    "apply_assignment_rules",
    "assign_project",
    "assignment_authorization",
    "authorize_rule_scope",
    "claim_authorization",
    "claim_project",
    "count_unassigned_projects",
    "create_rule",
    "delete_rule",
    "ensure_project_open",
    "get_rule",
    "group_read_authorization",
    "list_active_rules",
    "list_eligible_targets",
    "list_group_queue",
    "list_rules",
    "list_unassigned_projects",
    "merge_rule_target",
    "transfer_project",
    "update_rule",
    "validate_assignment_target",
    "validate_rule_target_pair",
]

#: The assignment modes (project_assignment_history.mode / the event's mode).
MODE_CLAIM = "claim"
MODE_ASSIGN = "assign"
MODE_TRANSFER = "transfer"
MODE_RULE = "rule"

#: The six ``assignment_rule_skipped`` reason dimensions (design ›
#: Configuration; threat-model S7).
SKIP_NO_RULE_MATCH = "noRuleMatch"
SKIP_TARGET_NOT_ACTIVE_PM = "targetNotActivePm"
SKIP_TARGET_NOT_COVERING = "targetNotCovering"
SKIP_TARGET_GROUP_MISSING = "targetGroupMissing"
SKIP_TARGET_LOOKUP_FAILED = "targetLookupFailed"
SKIP_ASSIGNMENT_CONFLICT = "assignmentConflict"


# --------------------------------------------------------------------------
# Row-derived authorization inputs (D4 / Workflows › Common command envelope)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ClaimAuthorization:
    """The Cedar inputs for a claim, derived from the loaded row.

    ``member_group_ids`` is resolved once per request and reused as the Cedar
    ``memberGroups`` set (present, even when empty, only when the loaded row is
    group-owned — the claim permit) and as the claim SQL ``ANY(%s)`` bind.
    """

    member_group_ids: tuple[str, ...]
    resource: str
    target_group: str | None
    member_groups: tuple[str, ...] | None
    extra_context: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AssignmentAuthorization:
    """The Cedar inputs for an assign/transfer decision, derived from the row.

    A group target decides on ``GroupTarget`` (no permit except the admin
    blanket — no group context); an unassigned row on ``UnassignedQueue``; a
    person-owned row on ``ProjectRecord`` with ``extra_context.targetOwner``;
    a group-owned row on ``GroupQueue`` with ``targetGroup``, the caller's
    ``memberGroups``/``administeredGroups`` and the target's
    ``targetUserGroups`` (all sets present even when empty).
    """

    resource: str
    target_group: str | None = None
    member_groups: tuple[str, ...] | None = None
    administered_groups: tuple[str, ...] | None = None
    target_user_groups: tuple[str, ...] | None = None
    extra_context: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class GroupScope:
    """The caller's group authority scope (one ``group_authority_scope`` read)
    for a group-scoped read — the group queue or the group-owned assignment
    target list."""

    member_groups: tuple[str, ...]
    administered_groups: tuple[str, ...]
    target_group: str | None = None


# --------------------------------------------------------------------------
# Error helpers (the design › Error model reasons)
# --------------------------------------------------------------------------


def _already_claimed(project_id: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT,
        reason="AlreadyClaimed",
        message=f"Project '{project_id}' is already owned",
    )


def _state_conflict(project_id: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT,
        reason="StateConflict",
        message=f"Project '{project_id}' ownership changed concurrently; re-submit",
    )


def _project_closed(project_id: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT,
        reason="ProjectClosed",
        message=f"Project '{project_id}' is closed and cannot be modified",
    )


def _invalid_target(message: str) -> TmfApiError:
    return TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidTarget", message=message)


def _invalid_group(group_id: str) -> TmfApiError:
    return _invalid_target(f"User group '{group_id}' does not exist")


def _service_unavailable(message: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="ServiceUnavailable",
        message=message,
    )


_DIRECTORY_UNREACHABLE = "The identity directory is unreachable"
_TARGET_DIRECTORY_UNREACHABLE = (
    "The identity directory is unreachable; the assignment target cannot be validated"
)

#: The in-transaction project re-load (the repository's validated column list
#: through the ``select_from`` builder — module-level, ``%s``-bound only). The
#: domain reads its own row so a caller's post-commit refresh failure cannot
#: abort the rule assignment (the delivered fail-safe refresh test).
_SELECT_PROJECT_BY_ID = select_from(
    repository._PROJECT_COLUMNS, "project_customer_project", where=("id = %s",)
)


def _id_text(value: Any) -> str | None:
    """Render a database id as a string (psycopg returns ``uuid.UUID`` for the
    uuid columns ``owner_group_id`` / ``previous_owner_group_id`` /
    ``target_group_id``; the history, the event payload and the resources carry
    the string form — D-1). ``None`` stays ``None``."""
    return str(value) if value is not None else None


def _rowcount_of(result: Any) -> int:
    rowcount = getattr(result, "rowcount", None)
    return rowcount if isinstance(rowcount, int) else 0


def _row_to_dict(columns: Sequence[str], row: Sequence[Any]) -> dict[str, Any]:
    return dict(zip(columns, row, strict=True))


def _get_project(conn: Executor, project_id: str) -> dict[str, Any] | None:
    rows = _rows_of(conn.execute(_SELECT_PROJECT_BY_ID, (project_id,)))
    if not rows:
        return None
    return _row_to_dict(repository._PROJECT_COLUMNS, rows[0])


def ensure_project_open(row: dict[str, Any]) -> None:
    """The uniform closed-project precondition (D6): a closed project rejects
    **every** mutation with 409 ``ProjectClosed``. Applied after authorization
    on every mutation path (the handler's early check and the domain service's
    in-txn re-check share this one helper)."""
    if str(row.get("state")) == "closed":
        raise _project_closed(str(row["id"]))


# --------------------------------------------------------------------------
# Directory resolution (one read per request; directory failure -> 503)
# --------------------------------------------------------------------------


def _resolve_member_group_ids(
    provider: ConnectionProvider | None, user_id: str
) -> tuple[str, ...]:
    try:
        return tuple(member_group_ids(user_id, provider=provider))
    except Exception as exc:  # directory failure -> fail closed 503
        raise _service_unavailable(_DIRECTORY_UNREACHABLE) from exc


def _resolve_group_authority_scope(
    provider: ConnectionProvider | None, user_id: str
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    try:
        members, admins = group_authority_scope(user_id, provider=provider)
    except Exception as exc:  # directory failure -> fail closed 503
        raise _service_unavailable(_DIRECTORY_UNREACHABLE) from exc
    return tuple(members), tuple(admins)


def _resolve_target_user_groups(
    provider: ConnectionProvider | None, user_id: str
) -> tuple[str, ...]:
    try:
        return tuple(target_user_group_ids(user_id, provider=provider))
    except Exception as exc:  # directory failure -> fail closed 503
        raise _service_unavailable(_DIRECTORY_UNREACHABLE) from exc


def claim_authorization(
    provider: ConnectionProvider | None, *, caller: str, row: dict[str, Any]
) -> ClaimAuthorization:
    """The row-derived claim decision inputs (ISS-1): the caller's memberships
    resolved once (reused for Cedar and the claim SQL bind); unassigned or
    person-owned rows decide on the role-only ``UnassignedQueue`` with no
    opt-in context; a group-owned row decides on ``GroupQueue`` with
    ``targetGroup = owner_group_id`` and the caller's ``memberGroups`` (a
    Cedar set present even when empty)."""
    group_ids = _resolve_member_group_ids(provider, caller)
    owner_group_id = row.get("owner_group_id")
    if owner_group_id is not None:
        return ClaimAuthorization(
            member_group_ids=group_ids,
            resource="GroupQueue",
            target_group=str(owner_group_id),
            member_groups=group_ids,
            extra_context={},
        )
    return ClaimAuthorization(
        member_group_ids=group_ids,
        resource="UnassignedQueue",
        target_group=None,
        member_groups=None,
        extra_context={},
    )


def assignment_authorization(
    provider: ConnectionProvider | None,
    *,
    caller: str,
    row: dict[str, Any],
    target_owner: str | None = None,
    target_group_id: str | None = None,
) -> AssignmentAuthorization:
    """The row-derived assign/transfer decision inputs.

    - ``targetGroupId`` (any row) → ``GroupTarget``, no context, no group read.
    - ``targetOwner`` on an unassigned row → ``UnassignedQueue``, no context.
    - ``targetOwner`` on a person-owned row → ``ProjectRecord`` with
      ``extra_context={"targetOwner": owner_user_id}`` (non-reserved).
    - ``targetOwner`` on a group-owned row → ``GroupQueue`` with ``targetGroup``,
      the caller's ``memberGroups``/``administeredGroups`` (one
      ``group_authority_scope`` read) and the target's ``targetUserGroups`` (one
      ``target_user_group_ids`` read), all sets present even when empty and no
      ``targetOwner``.
    """
    if (target_owner is None) == (target_group_id is None):
        raise domain.invalid_input(
            "Exactly one of targetOwner or targetGroupId is required"
        )
    if target_group_id is not None:
        return AssignmentAuthorization(resource="GroupTarget")
    owner_group_id = row.get("owner_group_id")
    owner_user_id = row.get("owner_user_id")
    if owner_group_id is not None:
        members, admins = _resolve_group_authority_scope(provider, caller)
        assert target_owner is not None  # validated above
        target_groups = _resolve_target_user_groups(provider, target_owner)
        return AssignmentAuthorization(
            resource="GroupQueue",
            target_group=str(owner_group_id),
            member_groups=members,
            administered_groups=admins,
            target_user_groups=target_groups,
            extra_context={},
        )
    if owner_user_id is not None:
        return AssignmentAuthorization(
            resource="ProjectRecord",
            extra_context={"targetOwner": str(owner_user_id)},
        )
    return AssignmentAuthorization(resource="UnassignedQueue")


def group_read_authorization(
    provider: ConnectionProvider | None, *, caller: str, target_group: str | None = None
) -> GroupScope:
    """One ``group_authority_scope`` read for a group-scoped read (the group
    queue read — ``target_group`` when a group is named; the group-owned
    ``assignmentTarget`` read — ``target_group = owner_group_id``). The sets are
    present even when empty."""
    members, admins = _resolve_group_authority_scope(provider, caller)
    return GroupScope(
        member_groups=members,
        administered_groups=admins,
        target_group=target_group,
    )


# --------------------------------------------------------------------------
# The unassigned queue (both owner columns null)
# --------------------------------------------------------------------------


def list_unassigned_projects(
    provider: ConnectionProvider | None, *, offset: int, limit: int
) -> tuple[int, list[dict[str, Any]]]:
    """The owner-less claim pool, FIFO by ``created_at`` (the shared unassigned
    predicate: BOTH owner columns null). Returns ``(total, page)`` for the
    TMF630 paging headers."""

    def work(conn: Executor) -> tuple[int, list[dict[str, Any]]]:
        return repository.list_unassigned_projects(conn, offset=offset, limit=limit)

    return db.transaction(work, provider=provider)


def count_unassigned_projects(provider: ConnectionProvider | None) -> int:
    def work(conn: Executor) -> int:
        return repository.count_unassigned_projects(conn)

    return db.transaction(work, provider=provider)


# --------------------------------------------------------------------------
# The in-transaction response owner label (display_names / group_names)
# --------------------------------------------------------------------------


def _attach_owner_labels(
    row: dict[str, Any], *, provider: ConnectionProvider | None
) -> dict[str, Any]:
    """Resolve the owner label on the same connection inside the write
    transaction: ``display_names([owner_user_id])`` for a person owner or
    ``group_names([owner_group_id])`` for a group owner (the label is the
    directory display name / the group's name, falling back to the identifier
    when the directory row is missing). A directory failure maps to 503 and
    rolls the transaction back."""
    labelled = dict(row)
    labelled["owner_display_name"] = None
    labelled["owner_group_name"] = None
    owner_group_id = row.get("owner_group_id")
    owner_user_id = row.get("owner_user_id")
    if owner_group_id is not None:
        group_id = str(owner_group_id)
        try:
            names = group_names([group_id], provider=provider)
        except Exception as exc:
            raise _service_unavailable(_DIRECTORY_UNREACHABLE) from exc
        label = names.get(group_id, group_id)
        labelled["owner_group_name"] = label
        labelled["owner_display_name"] = label
    elif owner_user_id is not None:
        user_id = str(owner_user_id)
        try:
            names = display_names([user_id], provider=provider)
        except Exception as exc:
            raise _service_unavailable(_DIRECTORY_UNREACHABLE) from exc
        labelled["owner_display_name"] = names.get(user_id, user_id)
    return labelled


# --------------------------------------------------------------------------
# The ownership commands — claim / assign / transfer
# --------------------------------------------------------------------------


def claim_project(
    provider: ConnectionProvider | None,
    *,
    project_id: str,
    actor: str,
    member_group_ids: Sequence[str] | None = None,
    order_id: str | None = None,
) -> tuple[dict[str, Any], list[OutboxRow]]:
    """Claim a project for the caller (mode ``claim``).

    The conditional ``UPDATE`` carries the membership predicate beside the owner
    predicate: ``WHERE id = %s AND owner_user_id IS NULL AND (owner_group_id IS
    NULL OR owner_group_id = ANY(%s))``. The membership list is resolved once
    per request when not passed (the claim authorization helper reuses it for
    the Cedar ``memberGroups`` set). An empty membership list matches only an
    unassigned row; a reassigned row or a lost race matches nothing → re-read →
    409 ``AlreadyClaimed``. No group existence check is required (the caller
    claims for themselves and the eligibility guard ran before)."""
    groups = (
        list(member_group_ids)
        if member_group_ids is not None
        else list(_resolve_member_group_ids(provider, actor))
    )

    def work(conn: Executor) -> tuple[dict[str, Any], list[OutboxRow]]:
        row = _get_project(conn, project_id)
        if row is None:
            raise domain.not_found("customer project", project_id)
        ensure_project_open(row)
        now = datetime.now(UTC)
        matched = repository.claim_project(
            conn,
            project_id=project_id,
            caller_user_id=actor,
            member_group_ids=groups,
        )
        if not matched:
            reloaded = _get_project(conn, project_id)
            if reloaded is None:  # pragma: no cover — loaded above
                raise domain.not_found("customer project", project_id)
            raise _already_claimed(project_id)
        previous_owner_user_id = _id_text(row.get("owner_user_id"))
        previous_owner_group_id = _id_text(row.get("owner_group_id"))
        repository.insert_assignment_history(
            conn,
            project_id=project_id,
            previous_owner_user_id=previous_owner_user_id,
            previous_owner_group_id=previous_owner_group_id,
            owner_user_id=actor,
            owner_group_id=None,
            mode=MODE_CLAIM,
            actor_user_id=actor,
            acted_at=now,
        )
        outbox = events.write_project_assignment_change_event(
            conn,
            project_id=project_id,
            customer_external_id=str(row["customer_external_id"]),
            previous_owner_user_id=previous_owner_user_id,
            previous_owner_group_id=previous_owner_group_id,
            owner_user_id=actor,
            owner_group_id=None,
            mode=MODE_CLAIM,
            actor_user_id=actor,
            assigned_at=now,
            order_id=order_id,
        )
        updated = _get_project(conn, project_id)
        assert updated is not None  # pragma: no cover — just updated
        return _attach_owner_labels(updated, provider=provider), [outbox]

    return db.transaction(work, provider=provider)


def _validate_command_target(
    target_owner: str | None, target_group_id: str | None
) -> tuple[str | None, str | None]:
    if (target_owner is None) == (target_group_id is None):
        raise domain.invalid_input(
            "Exactly one of targetOwner or targetGroupId is required"
        )
    if target_owner is not None and not target_owner.strip():
        raise domain.invalid_input("targetOwner must not be empty")
    if target_group_id is not None and not target_group_id.strip():
        raise domain.invalid_input("targetGroupId must not be empty")
    return target_owner, target_group_id


def _normalize_previous_owner(
    previous_owner: str | None,
    previous_owner_user_id: str | None,
    previous_owner_group_id: str | None,
) -> tuple[str | None, str | None]:
    """Accept the delivered ``previous_owner`` (a person id) alias beside the
    owner pair; the pair is the handler's loaded previous owner. A uuid column
    read (``uuid.UUID``) is rendered as a string (D-1)."""
    if previous_owner_user_id is None and previous_owner is not None:
        previous_owner_user_id = previous_owner
    return (
        _id_text(previous_owner_user_id),
        _id_text(previous_owner_group_id),
    )


def _run_assignment(
    provider: ConnectionProvider | None,
    *,
    project_id: str,
    actor: str,
    mode: str,
    target_owner: str | None,
    target_group_id: str | None,
    previous_owner_user_id: str | None,
    previous_owner_group_id: str | None,
    order_id: str | None,
) -> tuple[dict[str, Any], list[OutboxRow]]:
    """The shared conditional-assignment transaction (assign / transfer).

    A group target is existence-checked before the transaction
    (``directory.group_exists``) and re-checked inside it
    (``directory.group_exists_in`` on the same connection); false →
    400 ``InvalidTarget`` (no write, rollback). The conditional ``UPDATE``
    clears the other owner column and carries the loaded previous owner pair;
    rowcount 0 re-reads and raises 409 ``StateConflict``. The history row, the
    outbox event and the response owner-label read commit together."""
    if target_group_id is not None:
        try:
            exists = group_exists(target_group_id, provider=provider)
        except Exception as exc:
            raise _service_unavailable(_DIRECTORY_UNREACHABLE) from exc
        if not exists:
            raise _invalid_group(target_group_id)

    def work(conn: Executor) -> tuple[dict[str, Any], list[OutboxRow]]:
        row = _get_project(conn, project_id)
        if row is None:
            raise domain.not_found("customer project", project_id)
        ensure_project_open(row)
        if target_group_id is not None:
            try:
                exists_in_txn = group_exists_in(conn, target_group_id)
            except Exception as exc:
                raise _service_unavailable(_DIRECTORY_UNREACHABLE) from exc
            if not exists_in_txn:
                raise _invalid_group(target_group_id)
        now = datetime.now(UTC)
        if target_group_id is not None:
            matched = repository.assign_project_to_group(
                conn,
                project_id=project_id,
                target_group_id=target_group_id,
                previous_owner_user_id=previous_owner_user_id,
                previous_owner_group_id=previous_owner_group_id,
            )
            owner_user_id: str | None = None
            owner_group_id: str | None = target_group_id
        else:
            assert target_owner is not None  # validated by the caller
            matched = repository.assign_project_to_person(
                conn,
                project_id=project_id,
                target_owner=target_owner,
                previous_owner_user_id=previous_owner_user_id,
                previous_owner_group_id=previous_owner_group_id,
            )
            owner_user_id = target_owner
            owner_group_id = None
        if not matched:
            reloaded = _get_project(conn, project_id)
            if reloaded is None:  # pragma: no cover — loaded above
                raise domain.not_found("customer project", project_id)
            raise _state_conflict(project_id)
        repository.insert_assignment_history(
            conn,
            project_id=project_id,
            previous_owner_user_id=previous_owner_user_id,
            previous_owner_group_id=previous_owner_group_id,
            owner_user_id=owner_user_id,
            owner_group_id=owner_group_id,
            mode=mode,
            actor_user_id=actor,
            acted_at=now,
        )
        outbox = events.write_project_assignment_change_event(
            conn,
            project_id=project_id,
            customer_external_id=str(row["customer_external_id"]),
            previous_owner_user_id=previous_owner_user_id,
            previous_owner_group_id=previous_owner_group_id,
            owner_user_id=owner_user_id,
            owner_group_id=owner_group_id,
            mode=mode,
            actor_user_id=actor,
            assigned_at=now,
            order_id=order_id,
        )
        updated = _get_project(conn, project_id)
        assert updated is not None  # pragma: no cover — just updated
        return _attach_owner_labels(updated, provider=provider), [outbox]

    return db.transaction(work, provider=provider)


def assign_project(
    provider: ConnectionProvider | None,
    *,
    project_id: str,
    actor: str,
    target_owner: str | None = None,
    target_group_id: str | None = None,
    previous_owner: str | None = None,
    previous_owner_user_id: str | None = None,
    previous_owner_group_id: str | None = None,
    order_id: str | None = None,
) -> tuple[dict[str, Any], list[OutboxRow]]:
    """Manually assign a project to a person (``targetOwner``) or a user group
    (``targetGroupId``) — mode ``assign``. Exactly one target is required; the
    target is a person or a group, never both. Assigning to a person clears
    ``owner_group_id``; assigning to a group clears ``owner_user_id``. A group
    target needs no coverage test (existence only); a person target's coverage
    is validated by the handler's eligibility guard before this call. The
    loaded previous owner pair is carried in-txn; a conflict re-evaluates to 409
    ``StateConflict``."""
    target_owner, target_group_id = _validate_command_target(
        target_owner, target_group_id
    )
    previous_owner_user_id, previous_owner_group_id = _normalize_previous_owner(
        previous_owner, previous_owner_user_id, previous_owner_group_id
    )
    return _run_assignment(
        provider,
        project_id=project_id,
        actor=actor,
        mode=MODE_ASSIGN,
        target_owner=target_owner,
        target_group_id=target_group_id,
        previous_owner_user_id=previous_owner_user_id,
        previous_owner_group_id=previous_owner_group_id,
        order_id=order_id,
    )


def transfer_project(
    provider: ConnectionProvider | None,
    *,
    project_id: str,
    actor: str,
    target_owner: str | None = None,
    target_group_id: str | None = None,
    previous_owner: str | None = None,
    previous_owner_user_id: str | None = None,
    previous_owner_group_id: str | None = None,
    order_id: str | None = None,
) -> tuple[dict[str, Any], list[OutboxRow]]:
    """Transfer an owned project to a person (``targetOwner``) or a user group
    (``targetGroupId``) — mode ``transfer`` (the mirror of :func:`assign_project`)."""
    target_owner, target_group_id = _validate_command_target(
        target_owner, target_group_id
    )
    previous_owner_user_id, previous_owner_group_id = _normalize_previous_owner(
        previous_owner, previous_owner_user_id, previous_owner_group_id
    )
    return _run_assignment(
        provider,
        project_id=project_id,
        actor=actor,
        mode=MODE_TRANSFER,
        target_owner=target_owner,
        target_group_id=target_group_id,
        previous_owner_user_id=previous_owner_user_id,
        previous_owner_group_id=previous_owner_group_id,
        order_id=order_id,
    )


# --------------------------------------------------------------------------
# The eligibility guard (active, project-manager role, coverage direct ∪ group)
# --------------------------------------------------------------------------


def validate_assignment_target(
    provider: ConnectionProvider | None,
    *,
    user_id: str,
    customer_external_id: str | None = None,
    task: bool = False,
) -> None:
    """The eligibility guard — else 400 ``InvalidTarget`` naming the failing
    condition (the owner is unchanged).

    - **Person / claim target** (``task=False``): active → 400 `User '<id>' is
      not active`; holds ``customerProjectManager`` → 400 `User '<id>' does
      not hold the project-manager role`; effective coverage (direct ∪ group)
      of the project's customer → 400 `User '<id>' does not cover customer
      '<customer>'`. The same guard validates the caller as the claim target.
    - **Task target** (``task=True``): a value that resolves to a user group is
      refused **first** with 400 `User group '<id>' is not a person; a task can
      only be assigned to a person`; otherwise the active-user check → 400
      `User '<id>' is not an active user`.

    Fail direction: when the identity directory itself is unreachable the
    **manual** path fails closed with 503 ``ServiceUnavailable`` (never assigns
    unvalidated)."""
    try:
        if task:
            if group_exists(user_id, provider=provider):
                raise _invalid_target(
                    f"User group '{user_id}' is not a person; a task can only "
                    "be assigned to a person"
                )
            if not is_active_user(user_id, provider=provider):
                raise _invalid_target(f"User '{user_id}' is not an active user")
            return
        if not is_active_user(user_id, provider=provider):
            raise _invalid_target(f"User '{user_id}' is not active")
        if not is_active_project_manager(user_id, provider=provider):
            raise _invalid_target(
                f"User '{user_id}' does not hold the project-manager role"
            )
        if customer_external_id is None:
            raise ValueError("customer_external_id is required for a person target")
        if not covers_customer(user_id, customer_external_id, provider=provider):
            raise _invalid_target(
                f"User '{user_id}' does not cover customer '{customer_external_id}'"
            )
    except TmfApiError:
        raise
    except ValueError:
        raise
    except Exception as exc:  # directory unreachable → fail closed 503
        raise _service_unavailable(_TARGET_DIRECTORY_UNREACHABLE) from exc


# --------------------------------------------------------------------------
# Rule-based automatic assignment (D3/D8 — fail-safe, post-commit)
# --------------------------------------------------------------------------


class _RuleSkip(Exception):
    """Internal control flow: skip the rule assignment (rolls back the
    transaction) with a pinned ``assignment_rule_skipped`` reason."""

    def __init__(self, reason: str, error_type: str | None = None) -> None:
        self.reason = reason
        self.error_type = error_type
        super().__init__(reason)


def list_active_rules(provider: ConnectionProvider | None) -> list[dict[str, Any]]:
    """The active rules in configured order (``priority`` ascending; the unique
    priority is the deterministic first-match order)."""

    def work(conn: Executor) -> list[dict[str, Any]]:
        return repository.list_active_assignment_rules(conn)

    return db.transaction(work, provider=provider)


def _emit_rule_skipped(
    reason: str,
    *,
    customer: str | None,
    project_id: str,
    rule_id: str | None = None,
    error_type: str | None = None,
) -> None:
    """The ``assignment_rule_skipped`` CloudWatch metric (the fail-safe's
    visible signal — the unassigned queue is the recovery path; no alarm by
    design, #17 owns paging). The ``reason`` dimension is one of the six pinned
    values (design › Configuration); ``error_type`` carries the failure class
    on the lookup/conflict dimensions (ids and states only — never the
    exception text, AGENTS.md §8.5). One warning log carries the reason, the
    project id, the customer and the rule id."""
    _metrics.add_dimension("reason", reason)
    _metrics.add_metric("assignment_rule_skipped", "Count", 1)
    _logger.warning(
        "rule-based assignment skipped; the project stays unassigned",
        extra={
            "reason": reason,
            "customer": customer,
            "project_id": project_id,
            "rule_id": rule_id,
            "error_type": error_type,
        },
    )


def _run_rule_assignment(
    provider: ConnectionProvider | None,
    *,
    project_id: str,
    target_user_id: str | None,
    target_group_id: str | None,
    rule_id: str,
    order_id: str | None,
) -> list[OutboxRow]:
    """Transaction 2 of the rule path: the conditional assign with previous
    owner pair ``(None, None)`` (mode ``rule``, actor = the rule id), the
    history row and the outbox event. The group target is re-checked on the
    same connection (``group_exists_in``); a missing group or a conflict raises
    :class:`_RuleSkip` so the transaction rolls back."""

    def work(conn: Executor) -> list[OutboxRow]:
        row = _get_project(conn, project_id)
        if row is None:  # pragma: no cover — just created
            raise _RuleSkip(SKIP_ASSIGNMENT_CONFLICT)
        ensure_project_open(row)
        if target_group_id is not None:
            try:
                exists_in_txn = group_exists_in(conn, target_group_id)
            except Exception as exc:
                raise _RuleSkip(SKIP_TARGET_LOOKUP_FAILED, type(exc).__name__) from exc
            if not exists_in_txn:
                raise _RuleSkip(SKIP_TARGET_GROUP_MISSING)
        now = datetime.now(UTC)
        owner_user_id: str | None = target_user_id if target_group_id is None else None
        owner_group_id: str | None = _id_text(target_group_id)
        previous_owner_user_id = _id_text(row.get("owner_user_id"))
        previous_owner_group_id = _id_text(row.get("owner_group_id"))
        if target_group_id is not None:
            matched = repository.assign_project_to_group(
                conn,
                project_id=project_id,
                target_group_id=target_group_id,
                previous_owner_user_id=None,
                previous_owner_group_id=None,
            )
        else:
            assert target_user_id is not None
            matched = repository.assign_project_to_person(
                conn,
                project_id=project_id,
                target_owner=target_user_id,
                previous_owner_user_id=None,
                previous_owner_group_id=None,
            )
        if not matched:
            raise _RuleSkip(SKIP_ASSIGNMENT_CONFLICT)
        repository.insert_assignment_history(
            conn,
            project_id=project_id,
            previous_owner_user_id=previous_owner_user_id,
            previous_owner_group_id=previous_owner_group_id,
            owner_user_id=owner_user_id,
            owner_group_id=owner_group_id,
            mode=MODE_RULE,
            actor_user_id=rule_id,
            acted_at=now,
        )
        return [
            events.write_project_assignment_change_event(
                conn,
                project_id=project_id,
                customer_external_id=str(row["customer_external_id"]),
                previous_owner_user_id=previous_owner_user_id,
                previous_owner_group_id=previous_owner_group_id,
                owner_user_id=owner_user_id,
                owner_group_id=owner_group_id,
                mode=MODE_RULE,
                actor_user_id=rule_id,
                assigned_at=now,
                order_id=order_id,
            )
        ]

    return db.transaction(work, provider=provider)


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
    rule's customer, a target group that no longer exists, directory lookup
    error, OCC exhaustion — emits the ``assignment_rule_skipped`` metric with
    the reason dimension (one warning log naming the rule id, project id and
    customer) and leaves the project **unassigned** (the queue is the recovery
    path). It never raises into the caller and never blocks creation. Returns
    True when the project was assigned, False otherwise.

    A **group target** checks existence only (``directory.group_exists`` before
    the transaction, ``group_exists_in`` inside it — no membership or coverage
    test); a **person target** keeps the delivered active-PM + coverage
    validation. The actor is the rule id for both target kinds; a publish
    failure is contained (the outbox sweeper recovers it)."""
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

    rule_id = str(matched["id"])
    target_user_id = matched.get("target_user_id")
    target_group_id = matched.get("target_group_id")

    if target_group_id is not None:
        # Group target: existence only (no membership or coverage test).
        group_target = str(target_group_id)
        try:
            exists = group_exists(group_target, provider=provider)
        except Exception as exc:  # noqa: BLE001 — directory outage → fail safe
            _emit_rule_skipped(
                SKIP_TARGET_LOOKUP_FAILED,
                customer=customer_external_id,
                project_id=project_id,
                rule_id=rule_id,
                error_type=type(exc).__name__,
            )
            return False
        if not exists:
            _emit_rule_skipped(
                SKIP_TARGET_GROUP_MISSING,
                customer=customer_external_id,
                project_id=project_id,
                rule_id=rule_id,
            )
            return False
        rule_target_user_id: str | None = None
        rule_target_group_id: str | None = group_target
    elif target_user_id is not None:
        person_target = str(target_user_id)
        try:
            is_pm = is_active_project_manager(person_target, provider=provider)
        except Exception as exc:  # noqa: BLE001 — directory outage → fail safe
            _emit_rule_skipped(
                SKIP_TARGET_LOOKUP_FAILED,
                customer=customer_external_id,
                project_id=project_id,
                rule_id=rule_id,
                error_type=type(exc).__name__,
            )
            return False
        if not is_pm:
            _emit_rule_skipped(
                SKIP_TARGET_NOT_ACTIVE_PM,
                customer=customer_external_id,
                project_id=project_id,
                rule_id=rule_id,
            )
            return False
        try:
            covers = covers_customer(
                person_target, customer_external_id, provider=provider
            )
        except Exception as exc:  # noqa: BLE001 — directory outage → fail safe
            _emit_rule_skipped(
                SKIP_TARGET_LOOKUP_FAILED,
                customer=customer_external_id,
                project_id=project_id,
                rule_id=rule_id,
                error_type=type(exc).__name__,
            )
            return False
        if not covers:
            _emit_rule_skipped(
                SKIP_TARGET_NOT_COVERING,
                customer=customer_external_id,
                project_id=project_id,
                rule_id=rule_id,
            )
            return False
        rule_target_user_id = person_target
        rule_target_group_id = None
    else:  # pragma: no cover — the CHECK constraint forbids both null
        _emit_rule_skipped(
            SKIP_TARGET_LOOKUP_FAILED,
            customer=customer_external_id,
            project_id=project_id,
            rule_id=rule_id,
            error_type="InvalidRuleTarget",
        )
        return False

    try:
        outbox_rows = _run_rule_assignment(
            provider,
            project_id=project_id,
            target_user_id=rule_target_user_id,
            target_group_id=rule_target_group_id,
            rule_id=rule_id,
            order_id=order_id,
        )
    except _RuleSkip as skip:
        _emit_rule_skipped(
            skip.reason,
            customer=customer_external_id,
            project_id=project_id,
            rule_id=rule_id,
            error_type=skip.error_type,
        )
        return False
    except Exception as exc:  # noqa: BLE001 — conflict/OCC → fail safe
        _emit_rule_skipped(
            SKIP_ASSIGNMENT_CONFLICT,
            customer=customer_external_id,
            project_id=project_id,
            rule_id=rule_id,
            error_type=type(exc).__name__,
        )
        return False

    # Publish after commit (design D3 / Flow 2): publish failure is contained —
    # the outbox sweeper recovers the row; creation is never blocked.
    try:
        events.publish_rows(outbox_rows, provider=provider)
    except Exception as exc:  # noqa: BLE001 — publish failure never blocks creation
        _logger.warning(
            "assignment event publish failed; the outbox sweeper will recover it",
            extra={"project_id": project_id, "error_type": type(exc).__name__},
        )
    return True


# --------------------------------------------------------------------------
# Rule CRUD helpers (exactly-one target; group target admin-only via Cedar)
# --------------------------------------------------------------------------


def validate_rule_target_pair(
    target_user_id: str | None, target_group_id: str | None
) -> tuple[str | None, str | None]:
    """The exactly-one-target rule on a rule's target pair: exactly one of
    ``target_user_id`` or ``target_group_id`` is set, each non-blank → else
    400 ``InvalidInput``. The DB ``CHECK`` ck_project_assignment_rule_one_target
    is the backstop. A uuid column read (``uuid.UUID``) is rendered as a string
    (D-1)."""
    target_user_id = _id_text(target_user_id)
    target_group_id = _id_text(target_group_id)
    if target_user_id is not None and not target_user_id.strip():
        raise domain.invalid_input("targetUserId must not be empty")
    if target_group_id is not None and not target_group_id.strip():
        raise domain.invalid_input("targetGroupId must not be empty")
    if (target_user_id is None) == (target_group_id is None):
        raise domain.invalid_input(
            "Exactly one of targetUserId or targetGroupId is required"
        )
    return target_user_id, target_group_id


def merge_rule_target(
    existing: dict[str, Any], patch: dict[str, Any]
) -> tuple[str | None, str | None]:
    """Apply a merge-patch's target fields (at most ``targetUserId`` /
    ``targetGroupId``, present keys only) to the existing pair and validate the
    **resulting** pair (exactly one target → else 400 ``InvalidInput``).
    Retargeting from a person to a group must null the previous target in the
    same patch. The existing row's uuid ``target_group_id`` is rendered as a
    string (D-1)."""
    target_user_id: str | None = _id_text(existing.get("target_user_id"))
    target_group_id: str | None = _id_text(existing.get("target_group_id"))
    if "targetUserId" in patch:
        target_user_id = _id_text(patch["targetUserId"])
    if "targetGroupId" in patch:
        target_group_id = _id_text(patch["targetGroupId"])
    return validate_rule_target_pair(target_user_id, target_group_id)


def authorize_rule_scope(
    provider: ConnectionProvider | None,
    *,
    customer: str,
    target_user_id: str | None = None,
    target_group_id: str | None = None,
    rule_id: str | None = None,
    vp_client: PolicyClient | None = None,
) -> None:
    """The TM-3 scoping decision for a rule carrying ``customer`` and one
    target.

    A **person target** passes ``extra_context={"targetUserId": target}`` (the
    delivered non-reserved key, byte-identical); a **group target** passes the
    **dedicated** ``target_group=`` keyword parameter (context ``targetGroup``)
    and **no** ``targetUserId`` — never ``extra_context``, because
    ``targetGroup`` is a reserved key and ``authorize()`` raises ``ValueError``
    before any VP call or audit write (m-5733). The delivered program-manager
    permit's ``context has targetUserId`` guard then fails → PGM 403; an admin
    rides ``adminFullAccess``."""
    target_user_id, target_group_id = validate_rule_target_pair(
        target_user_id, target_group_id
    )
    if target_group_id is not None:
        authorize(
            action="manageProjectAssignment",
            resource="ProjectAssignmentRule",
            resource_id=rule_id,
            target_customer=customer,
            target_group=target_group_id,
            vp_client=vp_client,
            provider=provider,
        )
        return
    assert target_user_id is not None  # validated above
    authorize(
        action="manageProjectAssignment",
        resource="ProjectAssignmentRule",
        resource_id=rule_id,
        target_customer=customer,
        extra_context={"targetUserId": target_user_id},
        vp_client=vp_client,
        provider=provider,
    )


def get_rule(
    provider: ConnectionProvider | None, rule_id: str
) -> dict[str, Any] | None:
    def work(conn: Executor) -> dict[str, Any] | None:
        return repository.get_assignment_rule_by_id(conn, rule_id)

    return db.transaction(work, provider=provider)


def list_rules(
    provider: ConnectionProvider | None,
    *,
    offset: int,
    limit: int,
    active: bool | None = None,
    customer_external_id: str | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    def work(conn: Executor) -> tuple[int, list[dict[str, Any]]]:
        return repository.list_assignment_rules(
            conn,
            offset=offset,
            limit=limit,
            active=active,
            customer_external_id=customer_external_id,
        )

    return db.transaction(work, provider=provider)


def create_rule(
    provider: ConnectionProvider | None,
    *,
    priority: int,
    customer_external_id: str,
    target_user_id: str | None = None,
    target_group_id: str | None = None,
    active: bool,
    actor: str | None = None,
) -> dict[str, Any]:
    """Create a rule + its ``rule.create`` audit entry **in the same
    transaction** (TM-5). Validates exactly one target. A duplicate ``priority``
    raises ``UniqueViolation`` (the unique constraint) → the handler maps it to
    409."""
    target_user_id, target_group_id = validate_rule_target_pair(
        target_user_id, target_group_id
    )
    rule_id = str(uuid.uuid4())

    def work(conn: Executor) -> dict[str, Any]:
        row = repository.insert_assignment_rule(
            conn,
            rule_id=rule_id,
            priority=priority,
            customer_external_id=customer_external_id,
            target_user_id=target_user_id,
            target_group_id=target_group_id,
            active=active,
        )
        from galaxy_common.audit import write_audit_entry

        write_audit_entry(conn, action="rule.create", target=rule_id)
        return row

    return db.transaction(work, provider=provider)


def update_rule(
    provider: ConnectionProvider | None,
    *,
    rule_id: str,
    priority: int,
    customer_external_id: str,
    target_user_id: str | None = None,
    target_group_id: str | None = None,
    active: bool,
) -> dict[str, Any]:
    target_user_id, target_group_id = validate_rule_target_pair(
        target_user_id, target_group_id
    )

    def work(conn: Executor) -> dict[str, Any]:
        row = repository.update_assignment_rule(
            conn,
            rule_id=rule_id,
            priority=priority,
            customer_external_id=customer_external_id,
            target_user_id=target_user_id,
            target_group_id=target_group_id,
            active=active,
        )
        from galaxy_common.audit import write_audit_entry

        write_audit_entry(conn, action="rule.update", target=rule_id)
        return row

    return db.transaction(work, provider=provider)


def delete_rule(provider: ConnectionProvider | None, *, rule_id: str) -> None:
    def work(conn: Executor) -> None:
        repository.delete_assignment_rule(conn, rule_id=rule_id)
        from galaxy_common.audit import write_audit_entry

        write_audit_entry(conn, action="rule.delete", target=rule_id)

    db.transaction(work, provider=provider)


# --------------------------------------------------------------------------
# The group queue read (list_group_queue)
# --------------------------------------------------------------------------


def list_group_queue(
    provider: ConnectionProvider | None,
    *,
    offset: int,
    limit: int,
    group_id: str | None = None,
    group_ids: Sequence[str] | None = None,
    caller: str | None = None,
    admin: bool = False,
) -> tuple[int, list[dict[str, Any]]]:
    """The group queue page (FIFO: ``created_at ASC, id ASC``) and its total.

    Scope: a named group (``group_id``) filters to that group; a platform admin
    (``admin=True``) sees every group-owned project; otherwise the caller's
    member ∪ administered groups (resolved once through ``group_authority_scope``
    when ``group_ids`` is not passed — a caller in no group matches nothing).
    Each returned row carries ``owner_group_name``: the owning group's name in
    one batched ``directory.group_names`` query for the page's distinct group
    ids (no query for an empty page; a missing directory row falls back to the
    group identifier)."""
    if group_ids is not None:
        resolved_group_ids = list(group_ids)
    elif caller is not None and not admin and group_id is None:
        members, admins = _resolve_group_authority_scope(provider, caller)
        resolved_group_ids = list(dict.fromkeys([*members, *admins]))
    else:
        resolved_group_ids = []

    def work(conn: Executor) -> tuple[int, list[dict[str, Any]]]:
        return repository.list_group_queue(
            conn,
            offset=offset,
            limit=limit,
            group_id=group_id,
            group_ids=resolved_group_ids,
            admin=admin,
        )

    total, rows = db.transaction(work, provider=provider)
    page = [dict(row) for row in rows]
    page_ids: list[str] = []
    for row in page:
        group_key = _id_text(row.get("owner_group_id"))
        if group_key is not None and group_key not in page_ids:
            page_ids.append(group_key)
    names: dict[str, str] = {}
    if page_ids:
        try:
            names = group_names(page_ids, provider=provider)
        except Exception as exc:  # directory failure -> 503
            raise _service_unavailable(_DIRECTORY_UNREACHABLE) from exc
    for row in page:
        group_key = _id_text(row.get("owner_group_id"))
        if group_key is None:  # pragma: no cover — the queue predicate is NOT NULL
            continue
        row["owner_group_id"] = group_key
        row["owner_group_name"] = names.get(group_key, group_key)
    return total, page


# --------------------------------------------------------------------------
# The eligible-target read (list_eligible_targets) — D6 / ADV-2
# --------------------------------------------------------------------------


def list_eligible_targets(
    provider: ConnectionProvider | None,
    *,
    offset: int,
    limit: int,
    kind: str = "person",
    customer_external_id: str | None = None,
    task_owner_user_id: str | None = None,
    task: bool = False,
    group_filter_id: str | None = None,
    search: str | None = None,
    is_admin: bool = False,
) -> tuple[int, list[dict[str, Any]]]:
    """The eligible-target list (``AssignmentTargetEntry`` resources).

    ``kind="person"``: active project managers covering the project's customer
    (direct ∪ group), or for a group-owned project read by the owning group's
    administrator (``group_filter_id``) only members of that group; for a task
    (``task=True``) any active user other than the task's current owner
    (``task_owner_user_id``). ``kind="group"``: every user group by name —
    **admin only** (a non-admin gets 403 ``Forbidden``).

    ``search`` is trimmed and must be 1–100 characters → else 400
    ``InvalidInput``; it is escaped with the one shared
    ``galaxy_common.directory.escape_like`` helper and bound as
    ``%<escaped>%`` to the constant ``ILIKE %s ESCAPE '\\'`` predicate (matching
    the display-name expression and group names, never a user identifier for a
    labelled user). One batched ``group_names_for_users`` query per person page
    (none for an empty page). A directory failure maps to 503."""
    if kind not in ("person", "group"):
        raise domain.invalid_input("kind must be person or group")
    if kind == "group" and not is_admin:
        raise domain.forbidden("Access denied by policy")
    pattern: str | None = None
    if search is not None:
        trimmed = search.strip()
        if not 1 <= len(trimmed) <= 100:
            raise domain.invalid_input("search must be between 1 and 100 characters")
        pattern = "%" + escape_like(trimmed) + "%"
    search_flag = pattern is not None

    if kind == "group":
        count_sql, page_sql = repository.eligible_group_statements(search=search_flag)
        count_params: list[Any] = [pattern] if search_flag else []
        page_params = [*count_params, limit, offset]

        def work_group(conn: Executor) -> tuple[int, list[Any]]:
            count_rows = _rows_of(conn.execute(count_sql, tuple(count_params)))
            total = int(count_rows[0][0]) if count_rows else 0
            rows = _rows_of(conn.execute(page_sql, tuple(page_params)))
            return total, rows

        try:
            total, rows = db.transaction(work_group, provider=provider)
        except TmfApiError:
            raise
        except Exception as exc:
            raise _service_unavailable(_DIRECTORY_UNREACHABLE) from exc
        entries = [
            domain.assignment_target_entry_to_resource(
                target_id=str(row[0]),
                kind="group",
                display_name=str(row[1]),
            )
            for row in rows
        ]
        return total, entries

    if task:
        count_sql, page_sql = repository.eligible_person_statements(
            task=True, search=search_flag
        )
        base_params: list[Any] = [task_owner_user_id]
    else:
        if customer_external_id is None:
            raise ValueError(
                "customer_external_id is required for a project target list"
            )
        group_filter = group_filter_id is not None
        count_sql, page_sql = repository.eligible_person_statements(
            group_filter=group_filter, search=search_flag
        )
        base_params = [customer_external_id, customer_external_id]
        if group_filter:
            base_params.append(group_filter_id)
    if search_flag:
        assert pattern is not None
        base_params.extend([pattern, pattern])
    page_params = [*base_params, limit, offset]

    def work_person(conn: Executor) -> tuple[int, list[Any]]:
        count_rows = _rows_of(conn.execute(count_sql, tuple(base_params)))
        total = int(count_rows[0][0]) if count_rows else 0
        rows = _rows_of(conn.execute(page_sql, tuple(page_params)))
        return total, rows

    try:
        total, rows = db.transaction(work_person, provider=provider)
    except TmfApiError:
        raise
    except Exception as exc:
        raise _service_unavailable(_DIRECTORY_UNREACHABLE) from exc

    user_rows = [(str(row[0]), str(row[1])) for row in rows]
    user_ids = list(dict.fromkeys(user_id for user_id, _label in user_rows))
    names_by_user: dict[str, list[tuple[str, str]]] = {}
    if user_ids:
        try:
            names_by_user = group_names_for_users(user_ids, provider=provider)
        except Exception as exc:
            raise _service_unavailable(_DIRECTORY_UNREACHABLE) from exc
    entries = [
        domain.assignment_target_entry_to_resource(
            target_id=user_id,
            kind="person",
            display_name=label,
            user_groups=names_by_user.get(user_id, []),
        )
        for user_id, label in user_rows
    ]
    return total, entries
