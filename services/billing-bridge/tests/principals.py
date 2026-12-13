"""Shared test principals (verified callers) for the billing-bridge suite."""

from __future__ import annotations

from galaxy_common.auth import Caller

#: A user holding the ``order-operations`` role (allowed to mutate and to
#: retry — retry additionally requires a user principal, design D10). The
#: kebab spelling is accepted alongside the canonical camel Cognito group
#: (BB-DEV-4).
ORDER_OPERATIONS = Caller(kind="user", subject="ops-sub", roles=("order-operations",))

#: A user holding the canonical camel ``orderOperations`` Cognito group
#: (infra/lib/identity-stack.ts) — the gate must match this spelling too
#: (BB-DEV-4).
ORDER_OPERATIONS_CAMEL = Caller(
    kind="user", subject="ops-camel-sub", roles=("orderOperations",)
)

#: A user holding only the ``customerProjectManager`` role (denied commands).
PM = Caller(kind="user", subject="pm-sub", roles=("customerProjectManager",))

#: An admin user (covered by the delivered blanket ``adminFullAccess`` permit).
ADMIN = Caller(kind="user", subject="admin-sub", roles=("admin",))

#: The submitter system client (the future orchestration caller's M2M client,
#: pinned by client id — the publish-binding pattern). A machine never
#: retries a failed instruction (design D10).
SUBMITTER_M2M = Caller(kind="client", subject="client-billing-bridge-m2m", roles=())

#: The dedicated M2M publisher client (bound to ``billing-bridge`` only).
M2M = Caller(kind="client", subject="client-billing-bridge-m2m", roles=())
