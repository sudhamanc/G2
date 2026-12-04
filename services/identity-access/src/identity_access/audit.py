"""Audit entry writer — the same DSQL transaction as the change it records.

Design › Audit design: role/role-assignment changes, user deactivation and
assignment changes are recorded in ``identity_audit_entry`` **in the same
transaction** as the change they record, carrying the actor, action, target,
outcome, the request's correlation id and a timestamp. Denied/failed entries
are written by :func:`galaxy_common.policy.authorize` (the decision helper),
not here. Append-only by convention — no update/delete surface exists.
"""

from __future__ import annotations

from galaxy_common.auth import Caller, current_caller
from galaxy_common.db import Executor
from galaxy_common.observability import get_correlation, new_correlation_id

__all__ = ["write_audit_entry"]

_INSERT_SQL = (
    "INSERT INTO identity_audit_entry "
    "(actor, actor_kind, action, target, outcome, correlation_id) "
    "VALUES (%s, %s, %s, %s, %s, %s)"
)


def write_audit_entry(
    conn: Executor,
    *,
    action: str,
    target: str,
    outcome: str = "success",
    caller: Caller | None = None,
) -> None:
    """Append one audit entry inside the caller's open transaction.

    ``conn`` is the executor of the surrounding ``db.transaction()`` — the
    entry commits atomically with the change it records. The actor defaults to
    the verified caller of the current request.
    """
    resolved = caller if caller is not None else current_caller()
    correlation = get_correlation()
    correlation_id = correlation.correlation_id if correlation else new_correlation_id()
    actor = resolved.subject if resolved is not None else "anonymous"
    actor_kind = resolved.kind if resolved is not None else "user"
    conn.execute(
        _INSERT_SQL,
        (actor, actor_kind, action, target, outcome, correlation_id),
    )
