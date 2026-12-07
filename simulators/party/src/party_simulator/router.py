"""The party simulator Lambda entry point — dispatch, auth gate and handlers.

Implemented across tasks 7.2/7.3. The stack wires every contract route of
``galaxy-dev-party-simulator`` to **one** Lambda whose handler is
``party_simulator.router.handler``. Two surfaces (design D8):

- the **vendor-style data API** (``/customers``, ``/partyRoles``,
  ``/billingAccounts``) — unauthenticated, vendor-style errors;
- the **control API** (``/_sim/party/*``) — handler-side Cognito JWT + the
  delivered ``admin`` role (the CPQ-simulator D7 pattern; missing claim →
  fail closed).
"""

from __future__ import annotations

from typing import Any

__all__ = ["handler"]


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Lambda entry point (tasks 7.2/7.3)."""
    raise NotImplementedError("tasks 7.2/7.3")
