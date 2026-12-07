"""Shared test principals for the inventory-simulator suite.

A uniquely-named module (the ``cpq_testkit`` precedent) so this suite and the
inventory-sync service suite can be collected in one pytest run without the
``conftest`` module name colliding.
"""

from __future__ import annotations

from galaxy_common.auth import Caller

#: An admin user (the control API's admin role).
ADMIN = Caller(kind="user", subject="admin-sub", roles=("admin",))

#: A user holding only the ``orderOperations`` role (denied the control API).
ORDER_OPERATIONS = Caller(kind="user", subject="ops-sub", roles=("orderOperations",))
