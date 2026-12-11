"""Shared test principals (verified callers) for the event-hub suite."""

from __future__ import annotations

from galaxy_common.auth import Caller

#: The hub operator (Cedar: eventOperator role → hub registration + dead-letter ops).
OPERATOR = Caller(kind="user", subject="operator-sub", roles=("eventOperator",))

#: A platform admin (the delivered adminFullAccess policy).
ADMIN = Caller(kind="user", subject="admin-sub", roles=("admin",))

#: The demo publisher's M2M client — bound to the ``demo`` component only (D10).
M2M_DEMO = Caller(kind="client", subject="client-demo-m2m", roles=())

#: An M2M client bound to a different component (publishing as anything else
#: must be denied — the D10 binding test).
M2M_OTHER = Caller(kind="client", subject="client-other-m2m", roles=())
