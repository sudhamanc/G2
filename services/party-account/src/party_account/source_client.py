"""The source-of-truth pull client (design §3/§10 — task 3.3).

Pulls the three listings (``/customers``, ``/partyRoles``,
``/billingAccounts``) from the **fixed** ``PARTY_SYSTEM_BASE_URL`` stack
configuration (D10) — **never a caller-supplied URL** (no SSRF surface,
T-7). The only outbound calls this component makes are to this fixed base URL
and the hub publish URL; swapping the party simulator for a live system is a
configuration change (the sync routine's call site is the seam).

Bounded read timeouts on every call. A connection error, timeout, 5xx or any
unexpected status raises :class:`SourceUnavailableError` — the sync routine
maps it to the failed sync-run record (last-known-good references survive).

The data endpoints are unauthenticated (vendor-style, design D8 — the
simulator stands in for a real source-of-truth API; when a live system is
swapped in, the future integration-hub registry's auth configuration governs).
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Protocol

__all__ = [
    "SYSTEM_OF_RECORD",
    "SourceClient",
    "SourceTransport",
    "SourceUnavailableError",
]

#: The system-of-record identifier the projection stamps on every reference
#: (the ``externalId[].owner`` / ``systemOfRecord`` value). The live-swap seam
#: is the base URL configuration (D10); a live system's identifier replaces
#: this constant when the registry lands (integration-hub era).
SYSTEM_OF_RECORD = "party-simulator"

#: Bounded read timeout for every source call (design §11).
_READ_TIMEOUT_S = 10.0

#: Bounded connect timeout.
_CONNECT_TIMEOUT_S = 5.0


class SourceUnavailableError(Exception):
    """The source of truth is unavailable (connection error, timeout, 5xx)."""


class SourceTransport(Protocol):
    """The HTTP surface the client uses (injectable for tests)."""

    def get(self, *, url: str, timeout_s: float) -> tuple[int, bytes]: ...


class _UrllibTransport:
    """The default transport: ``urllib.request`` (no new dependency)."""

    def get(self, *, url: str, timeout_s: float) -> tuple[int, bytes]:
        request = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=timeout_s) as response:
                return int(response.status), response.read()
        except urllib.error.HTTPError as exc:
            # A 5xx is a source outage; a 4xx is likewise unexpected for the
            # fixed listing paths — both map to SourceUnavailableError at the
            # call site (the error body never carries secrets).
            return int(exc.code), exc.read()


class SourceClient:
    """Pulls the source listings from the fixed base URL (D10).

    The base URL is set **once** at construction (from the
    ``PARTY_SYSTEM_BASE_URL`` stack configuration in ``deps.py``) — there is
    no method that accepts a URL, so a caller-supplied URL can never reach
    the transport (T-7).
    """

    def __init__(
        self,
        *,
        base_url: str,
        read_timeout_s: float = _READ_TIMEOUT_S,
        transport: SourceTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._read_timeout_s = read_timeout_s
        self._transport: SourceTransport = (
            transport if transport is not None else _UrllibTransport()
        )

    @property
    def base_url(self) -> str:
        return self._base_url

    def list_customers(self) -> list[dict[str, Any]]:
        """``GET {base}/customers`` — the full customer listing."""
        return self._get_listing("/customers")

    def list_party_roles(self) -> list[dict[str, Any]]:
        """``GET {base}/partyRoles`` — the full party-role listing."""
        return self._get_listing("/partyRoles")

    def list_billing_accounts(self) -> list[dict[str, Any]]:
        """``GET {base}/billingAccounts`` — the full billing-account listing."""
        return self._get_listing("/billingAccounts")

    def _get_listing(self, path: str) -> list[dict[str, Any]]:
        if not self._base_url:
            raise SourceUnavailableError("PARTY_SYSTEM_BASE_URL is not configured")
        url = urllib.parse.urljoin(self._base_url + "/", path.lstrip("/"))
        try:
            status, body = self._transport.get(url=url, timeout_s=self._read_timeout_s)
        except SourceUnavailableError:
            raise
        except Exception as exc:
            # The error names only the exception type (no URL/credential echo).
            raise SourceUnavailableError(
                f"source of truth unreachable: {type(exc).__name__}"
            ) from exc
        if status >= 500 or status >= 400:
            raise SourceUnavailableError(f"source of truth returned HTTP {status}")
        try:
            parsed = json.loads(body.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise SourceUnavailableError("source listing was not valid JSON") from exc
        if not isinstance(parsed, list):
            raise SourceUnavailableError("source listing was not a JSON array")
        return [item for item in parsed if isinstance(item, dict)]
