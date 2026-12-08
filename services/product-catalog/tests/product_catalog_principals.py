"""Shared test principals (verified callers) for the product-catalog suite."""

from __future__ import annotations

from galaxy_common.auth import Caller

#: A user holding the ``catalogManager`` role (allowed to mutate).
CATALOG_MANAGER = Caller(kind="user", subject="cm-sub", roles=("catalogManager",))

#: A user holding only the ``customerProjectManager`` role (denied mutations).
PM = Caller(kind="user", subject="pm-sub", roles=("customerProjectManager",))

#: An admin user (covered by the delivered blanket ``adminFullAccess`` permit).
ADMIN = Caller(kind="user", subject="admin-sub", roles=("admin",))

#: The dedicated M2M publisher client (bound to ``product-catalog`` only).
M2M = Caller(kind="client", subject="client-product-catalog-m2m", roles=())
