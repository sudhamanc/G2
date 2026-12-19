"""Shared test principals (verified callers) for the service-catalog suite."""

from __future__ import annotations

from galaxy_common.auth import Caller

#: A user holding the ``serviceDesigner`` role (allowed to mutate).
SERVICE_DESIGNER = Caller(kind="user", subject="sd-sub", roles=("serviceDesigner",))

#: A ``catalogManager``-only user (must NOT be granted ``manageServiceCatalog``).
CATALOG_MANAGER = Caller(kind="user", subject="cm-sub", roles=("catalogManager",))

#: A customer project manager (read-only).
PM = Caller(kind="user", subject="pm-sub", roles=("customerProjectManager",))

#: An admin user (covered by the delivered blanket ``adminFullAccess`` permit —
#: the only role that may approve/reject a promotion).
ADMIN = Caller(kind="user", subject="admin-sub", roles=("admin",))

#: An M2M client (e.g. service-ordering evaluating decomposition).
M2M = Caller(kind="client", subject="client-service-ordering-m2m", roles=())
