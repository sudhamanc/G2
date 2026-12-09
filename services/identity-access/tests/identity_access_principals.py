"""Shared test principals (verified callers) for the identity-access suite."""

from __future__ import annotations

from galaxy_common.auth import Caller

ADMIN = Caller(kind="user", subject="admin-sub", roles=("admin",))
PM = Caller(kind="user", subject="pm-sub", roles=("customerProjectManager",))
M2M = Caller(kind="client", subject="client-m2m", roles=())
