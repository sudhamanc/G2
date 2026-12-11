"""Verified callers for the service-catalog test-engineer suites (unique module name)."""

from __future__ import annotations

from galaxy_common.auth import Caller

SERVICE_DESIGNER = Caller(kind="user", subject="sd-sub", roles=("serviceDesigner",))
CATALOG_MANAGER = Caller(kind="user", subject="cm-sub", roles=("catalogManager",))
PM = Caller(kind="user", subject="pm-sub", roles=("customerProjectManager",))
M2M = Caller(kind="client", subject="client-service-ordering-m2m", roles=())
