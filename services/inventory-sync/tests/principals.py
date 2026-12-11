"""Shared test principals (verified callers) for the inventory-sync suite."""

from __future__ import annotations

from galaxy_common.auth import Caller

#: A user holding the ``orderOperations`` role (allowed to mutate).
ORDER_OPERATIONS = Caller(kind="user", subject="ops-sub", roles=("orderOperations",))

#: A user holding only the ``customerProjectManager`` role (denied commands).
PM = Caller(kind="user", subject="pm-sub", roles=("customerProjectManager",))

#: An admin user (covered by the delivered blanket ``adminFullAccess`` permit).
ADMIN = Caller(kind="user", subject="admin-sub", roles=("admin",))

#: The submitter system client (the future orchestration caller's M2M client,
#: pinned by client id — the publish-binding pattern).
SUBMITTER_M2M = Caller(kind="client", subject="client-inventory-sync-m2m", roles=())

#: The dedicated M2M publisher client (bound to ``inventory-sync`` only).
M2M = Caller(kind="client", subject="client-inventory-sync-m2m", roles=())
