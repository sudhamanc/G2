"""The source-of-truth pull client (design §3 — fixed base URL, bounded timeouts).

Implemented in task 3.3: pulls the three listings (``/customers``,
``/partyRoles``, ``/billingAccounts``) from the **fixed**
``PARTY_SYSTEM_BASE_URL`` stack configuration — never a caller-supplied URL
(no SSRF surface, T-7).
"""

from __future__ import annotations

from typing import Any

__all__ = ["SourceClient", "SourceUnavailableError"]


class SourceUnavailableError(Exception):
    """The source of truth is unavailable (connection error, timeout, 5xx)."""


class SourceClient:
    """Pulls the source listings from the fixed base URL (D10)."""

    def __init__(self, *, base_url: str, timeout_s: float = 10.0) -> None:
        self._base_url = base_url
        self._timeout_s = timeout_s

    def list_customers(self) -> list[dict[str, Any]]:
        raise NotImplementedError("task 3.3")

    def list_party_roles(self) -> list[dict[str, Any]]:
        raise NotImplementedError("task 3.3")

    def list_billing_accounts(self) -> list[dict[str, Any]]:
        raise NotImplementedError("task 3.3")
