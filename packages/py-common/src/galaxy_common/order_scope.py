"""Shared order-read customer scoping helpers (scope-order-reads-to-assigned-
customers, task 1.2; design › Handlers › py-common helpers).

Both ``product-ordering`` and ``service-ordering`` read paths share this one
definition of a customer-scoped caller and this one item-decision helper — no
second implementation:

- :func:`is_customer_scoped` — the spec's single role classification: a user
  caller is customer-scoped when it holds ``customerProjectManager`` or
  ``programManager`` and none of ``admin``, ``orderOperations``,
  ``integrationEngineer`` or ``internalReadOnly``. Clients (M2M) and callers
  holding neither scoped role are unrestricted.
- :func:`customer_scope_for_reads` — the decision-time customer keys for a
  scoped caller: the delivered ``directory.customer_scope`` list (own
  assignments plus, only for ``programManager``, the supervised PMs' customers
  union), read on every request (no cache, so unassignment and role changes
  take effect on the next read). Any directory exception fails closed as TMF
  503 ``PolicyServiceUnavailable`` with no audit write (TM-02) and is logged
  once as a warning with the correlation id and no customer keys.
- :func:`order_read_item_authorize` — the single item-decision call on the
  record resource with the parent order's effective customer keys. ``_CONTAINS_ANY
  = True`` (default) makes one :func:`galaxy_common.policy.authorize` call
  carrying the sorted distinct ``targetCustomers`` set (``{"set": []}`` when
  empty). ``_CONTAINS_ANY = False`` is the one-constant fallback for a policy
  engine without the ``containsAny`` operator: a per-key ``targetCustomer``
  loop (first ALLOW returns, first 503 propagates, all-deny re-raises the last
  403) and an empty target set making exactly one call with neither key — no
  ``""`` sentinel (TM-04).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable

from galaxy_common.auth import Caller, current_caller
from galaxy_common.db import ConnectionProvider
from galaxy_common.directory import customer_scope
from galaxy_common.observability import get_correlation, new_correlation_id
from galaxy_common.policy import PolicyClient, authorize
from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = [
    "SCOPED_ROLES",
    "UNRESTRICTED_ORDER_ROLES",
    "customer_scope_for_reads",
    "is_customer_scoped",
    "order_read_item_authorize",
]

#: Roles whose holder reads only the orders of assigned customers.
SCOPED_ROLES = frozenset({"customerProjectManager", "programManager"})

#: Roles that keep full order-read access (and win over a scoped role when a
#: caller holds both — the spec's precedence rule).
UNRESTRICTED_ORDER_ROLES = frozenset(
    {"admin", "orderOperations", "integrationEngineer", "internalReadOnly"}
)

#: Build-stage switch (HLD Open Question 1 / D3, TM-04). True uses the
#: ``containsAny`` context key (one decision per item read); False uses the
#: delivered ``.contains(targetCustomer)`` permit shape with a per-key loop and
#: a single no-target call for an empty target set (no ``""`` sentinel).
_CONTAINS_ANY = True

_logger = logging.getLogger(__name__)


def is_customer_scoped(caller: Caller | None = None) -> bool:
    """True iff ``caller`` (default: the verified caller) is customer-scoped.

    ``None``, non-user (M2M client) callers and users holding no scoped role
    are False. A scoped role wins only when none of the unrestricted roles is
    held (for example a caller holding ``customerProjectManager`` and
    ``orderOperations`` is unrestricted).
    """
    resolved = caller if caller is not None else current_caller()
    if resolved is None or resolved.kind != "user":
        return False
    roles = set(resolved.roles)
    return bool(roles & SCOPED_ROLES) and not (roles & UNRESTRICTED_ORDER_ROLES)


def customer_scope_for_reads(
    provider: ConnectionProvider | None = None,
    directory_provider: ConnectionProvider | None = None,
) -> list[str] | None:
    """The caller's customer keys for order reads, or None when unrestricted.

    Returns ``None`` for an M2M client, an unrestricted role, a user holding
    neither scoped role, or no caller (no directory read occurs). For a
    customer-scoped caller returns the delivered
    :func:`galaxy_common.directory.customer_scope` list (own assignments plus,
    only for ``programManager``, the supervised PMs' customers union) read
    fresh on every call — no cache, so unassignment/role changes take effect on
    the next request. An empty list is a scoped caller with no assignments.

    Fail-closed (TM-02): any directory exception is caught, logged once as a
    warning with the correlation id and no customer keys, and re-raised as
    ``TmfApiError(DOWNSTREAM_UNAVAILABLE, reason="PolicyServiceUnavailable")``
    (TMF 503). No audit write is attempted (the failing directory holds it).
    """
    caller = current_caller()
    if caller is None or not is_customer_scoped(caller):
        return None
    dir_provider = directory_provider if directory_provider is not None else provider
    try:
        scope, _ = customer_scope(caller.subject, caller.roles, provider=dir_provider)
    except Exception as exc:
        correlation = get_correlation()
        correlation_id = (
            correlation.correlation_id if correlation else new_correlation_id()
        )
        _logger.warning(
            "order-read customer scope lookup failed; failing closed",
            exc_info=exc,
            extra={
                "correlation_id": correlation_id,
                "action": "customer_scope_for_reads",
            },
        )
        raise TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="PolicyServiceUnavailable"
        ) from exc
    return scope


def order_read_item_authorize(
    *,
    action: str,
    resource: str,
    resource_id: str,
    target_customers: Iterable[str],
    vp_client: PolicyClient | None = None,
    provider: ConnectionProvider | None = None,
    directory_provider: ConnectionProvider | None = None,
) -> None:
    """Decide one order record read for the parent order's customer keys.

    Returns only on an explicit ALLOW; a deny raises TMF 403 and an unavailable
    decision context raises TMF 503 ``PolicyServiceUnavailable`` (through
    :func:`galaxy_common.policy.authorize`).

    ``_CONTAINS_ANY = True``: exactly one ``authorize`` call with
    ``target_customers=sorted(set(target_customers))`` (empty → ``{"set": []}``).

    ``_CONTAINS_ANY = False``: per-key ``target_customer`` loop over the sorted
    distinct keys — first ALLOW returns, first 503 propagates immediately, and
    if every key denies the last 403 is re-raised. An empty target set makes
    exactly one call with neither ``targetCustomer`` nor ``targetCustomers``
    (no ``""`` sentinel): the fallback permits' ``context has targetCustomer``
    guard denies a scoped caller while unrestricted and Client permits allow.
    """
    if _CONTAINS_ANY:
        authorize(
            action=action,
            resource=resource,
            resource_id=resource_id,
            target_customers=sorted(set(target_customers)),
            vp_client=vp_client,
            provider=provider,
            directory_provider=directory_provider,
        )
        return

    keys = sorted(set(target_customers))
    if not keys:
        authorize(
            action=action,
            resource=resource,
            resource_id=resource_id,
            vp_client=vp_client,
            provider=provider,
            directory_provider=directory_provider,
        )
        return

    last_deny: TmfApiError | None = None
    for key in keys:
        try:
            authorize(
                action=action,
                resource=resource,
                resource_id=resource_id,
                target_customer=key,
                vp_client=vp_client,
                provider=provider,
                directory_provider=directory_provider,
            )
            return
        except TmfApiError as exc:
            if exc.kind is TmfErrorKind.AUTHORIZATION:
                last_deny = exc
                continue
            # A 503 (or any other mapped failure) propagates immediately: fail
            # closed, never try the next key.
            raise
    assert last_deny is not None
    raise last_deny
