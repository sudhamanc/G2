"""Shared test principals (verified callers) for the service-ordering suite."""

from __future__ import annotations

from galaxy_common.auth import Caller

#: A user holding the ``orderOperations`` role (allowed to mutate).
ORDER_OPERATIONS = Caller(kind="user", subject="ops-sub", roles=("orderOperations",))

#: A user holding only the ``customerProjectManager`` role (denied commands;
#: reads are auth-only — any valid token reads).
PM = Caller(kind="user", subject="pm-sub", roles=("customerProjectManager",))

#: An admin user (covered by the delivered blanket ``adminFullAccess`` permit).
ADMIN = Caller(kind="user", subject="admin-sub", roles=("admin",))

#: The dedicated service-ordering M2M client (the command machine caller and
#: the event publisher — one client, three audiences; bound to the
#: ``service-ordering`` source component only).
M2M = Caller(kind="client", subject="client-service-ordering-m2m", roles=())
