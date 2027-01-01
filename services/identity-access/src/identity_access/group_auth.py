"""The single group authorization helper for the user-group handlers
(add-user-groups task 3.1; design › Handlers › Authorization helper; ADR-0051).

Every new group handler (`userGroup`, `userGroupMember`, `userGroupAuthority`
and the extended `GET /user?search=`) decides through
:func:`_authorize_group` so there is one Cedar call shape and one fail-closed
path:

- **User caller without the ``admin`` role:** resolve the caller's directory
  scope once — effective customer coverage (direct ∪ group-covered; a
  ``programManager``'s supervised union) **and** the administered group ids —
  through ``galaxy_common.directory.resolve_scope`` in one DSQL transaction,
  then call ``galaxy_common.policy.authorize`` with
  ``group_authority=True``, ``group_authority_scope=scope.administered_groups``
  and ``directory_scope=(scope.assigned_customers, scope.supervised_pm_ids)``
  (one resolution serves both the Cedar context and the handler's
  row-filtering). The resolved :class:`~galaxy_common.directory.DirectoryScope`
  is returned to the caller.
- **Admin user or any other principal kind:** call
  ``galaxy_common.policy.authorize`` directly — no administered-groups read
  runs. An admin passes through the delivered ``adminFullAccess`` blanket; a
  Client (M2M) token holds no permit for the new user-only actions → 403.

Fail closed: a directory read failure maps to a TMF 503
``PolicyServiceUnavailable`` **and** one ``request.unavailable`` audit row
(the delivered ``galaxy_common.policy`` outage shape); if that audit write
itself fails, the failure propagates as a contained 500
(``RuntimeError("authorization audit write failed; request stays denied")``)
and the request stays denied (TM-05). A Cedar deny (403) and a policy outage
(503) are mapped and audited by ``galaxy_common.policy.authorize``.
"""

from __future__ import annotations

import logging
from typing import Any

from galaxy_common import db
from galaxy_common.auth import Caller, current_caller
from galaxy_common.directory import DirectoryScope, resolve_scope
from galaxy_common.policy import authorize
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from identity_access import deps
from identity_access.audit import write_audit_entry

__all__ = ["_authorize_group"]

_logger = logging.getLogger(__name__)

_ADMIN_ROLE = "admin"


def _fail_closed(
    caller: Caller,
    *,
    action: str,
    resource: str,
    resource_id: str | None = None,
    exc: BaseException | None = None,
) -> TmfApiError:
    """Record the ``request.unavailable`` audit row and return the 503 error.

    Mirrors the delivered ``galaxy_common.policy`` directory-failure path: the
    target is ``resource`` or ``resource:<id>`` exactly as ``authorize``
    writes it, the outcome is ``failed``, and an audit-write failure raises the
    contained 500 (``RuntimeError``) while the request stays denied (TM-05).
    """
    target = resource if resource_id is None else f"{resource}:{resource_id}"
    _logger.warning(
        "identity directory read failed; failing closed",
        exc_info=exc,
        extra={"action": action, "target": target},
    )

    def work(conn: Any) -> None:
        write_audit_entry(
            conn,
            action="request.unavailable",
            target=target,
            outcome="failed",
            caller=caller,
        )

    try:
        db.transaction(work, provider=deps.get_provider())
    except Exception as audit_exc:
        _logger.error(
            "authorization audit write failed; the request stays denied",
            exc_info=audit_exc,
            extra={
                "outcome": "failed",
                "action": "request.unavailable",
                "target": target,
            },
        )
        raise RuntimeError(
            "authorization audit write failed; request stays denied"
        ) from audit_exc
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="PolicyServiceUnavailable"
    )


def _authorize_group(
    action: str,
    resource: str,
    resource_id: str | None = None,
    target_group: str | None = None,
) -> DirectoryScope | None:
    """Decide one group action through Cedar; return the resolved scope.

    Returns the :class:`DirectoryScope` for a non-admin user caller (used by
    the handlers for row-filtering, and by the Cedar context), or ``None``
    for an admin user or any other principal kind (no administered-groups
    read ran).

    Raises ``TmfApiError(AUTHORIZATION)`` on a Cedar deny (403),
    ``TmfApiError(DOWNSTREAM_UNAVAILABLE, reason="PolicyServiceUnavailable")``
    when a decision cannot be produced (503), and ``RuntimeError`` (contained
    500) when an outage also breaks the audit write — the request stays denied
    in every failure case.
    """
    caller = current_caller()
    if caller is None:
        # Defensive: only reachable behind tmf_handler(auth=...).
        raise RuntimeError(
            "identity_access.group_auth._authorize_group() requires an "
            "authenticated caller"
        )

    if caller.kind == "user" and _ADMIN_ROLE not in caller.roles:
        try:
            scope = resolve_scope(
                caller.subject,
                caller.roles,
                include_administered_groups=True,
                provider=deps.get_provider(),
            )
        except Exception as exc:
            raise _fail_closed(
                caller,
                action=action,
                resource=resource,
                resource_id=resource_id,
                exc=exc,
            ) from exc
        authorize(
            action=action,
            resource=resource,
            resource_id=resource_id,
            target_group=target_group,
            group_authority=True,
            group_authority_scope=scope.administered_groups,
            directory_scope=(scope.assigned_customers, scope.supervised_pm_ids),
            vp_client=deps.get_vp_client(),
            provider=deps.get_provider(),
        )
        return scope

    # Admin user: passes through the delivered adminFullAccess blanket with
    # no administered-groups read. Any other kind (a Client) gets no permit
    # from the new user-only actions → 403.
    authorize(
        action=action,
        resource=resource,
        resource_id=resource_id,
        target_group=target_group,
        vp_client=deps.get_vp_client(),
        provider=deps.get_provider(),
    )
    return None
