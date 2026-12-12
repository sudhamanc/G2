"""Shared test principals (verified callers) for the orchestration suite."""

from __future__ import annotations

from galaxy_common.auth import Caller

#: A user holding the ``orderOperations`` role (allowed commands AND reads —
#: the Cedar grant covers both actions).
ORDER_OPERATIONS = Caller(kind="user", subject="ops-sub", roles=("orderOperations",))

#: A user holding only the ``customerProjectManager`` role — denied BOTH
#: ``orchestrationCommand`` and ``viewOrchestrationData`` (m-1129 /
#: TM-ORCH-01: a PM sees only assigned customers via the project-management
#: projections; orchestration plans carry no customer row key).
PM = Caller(kind="user", subject="pm-sub", roles=("customerProjectManager",))

#: An admin user (covered by the delivered blanket ``adminFullAccess`` permit).
ADMIN = Caller(kind="user", subject="admin-sub", roles=("admin",))

#: The dedicated orchestration M2M client (the event publisher and the
#: upstream/catalog reader — bound to the ``orchestration`` source component
#: only; it never calls the TMF701 API, design › D14).
M2M = Caller(kind="client", subject="client-orchestration-m2m", roles=())
