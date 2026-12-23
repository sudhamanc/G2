"""Shared test staging for the notifications tests (the project-management
conftest pattern — but in a **uniquely-named module**: the bare ``conftest``
module name collides when several packages are collected in one pytest run,
so the tests import from here instead)."""

from __future__ import annotations

from typing import Any

from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult

__all__ = ["ADMIN", "OPS", "PM", "FakePolicyClient"]

#: The staged principals (the delivered pattern).
ADMIN = Caller(kind="user", subject="user-admin", roles=("admin",))
OPS = Caller(kind="user", subject="user-ops", roles=("orderOperations",))
PM = Caller(kind="user", subject="pm-1", roles=("customerProjectManager",))


class FakePolicyClient:
    """Records decisions; returns a scripted decision or raises (the
    project-management conftest pattern)."""

    def __init__(self, decision: str = "ALLOW", raises: Exception | None = None):
        self.decision = decision
        self.raises = raises
        self.calls: list[dict[str, Any]] = []

    def is_authorized(
        self,
        *,
        policy_store_id: str,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> IsAuthorizedResult:
        self.calls.append(
            {
                "action": action,
                "resource": resource,
                "principal": principal,
                "context": context,
            }
        )
        if self.raises is not None:
            raise self.raises
        return IsAuthorizedResult(decision=self.decision)
