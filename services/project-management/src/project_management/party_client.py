"""The party-account customer-reference resolution client (design §3 step 2,
§6, D12 — task lld-1).

``GET {PARTY_ACCOUNT_BASE_URL}/galaxy/party-account/v1/reference/customer/
{externalId}`` (``resolveReferenceByExternalId``, contract › party-account)
with the component's **own** M2M token. The base URL is fixed stack
configuration (``PARTY_ACCOUNT_BASE_URL``, §8) — never derived from request or
event data, no SSRF surface.

**Why resolve, not read the relatedParty id directly (D12):** the order's
``relatedParty`` customer id is an *unvalidated external reference* from the
order source (CPQ); party-account is the authoritative registry of customer
references and the PM-assignment key (``identity_customer_assignment.customer_key``)
is the **registered** customer external id. Attributing a project to an
unregistered id would silently create a project no PM is assigned to — scoping
broken with no error. Resolution makes that a visible, fail-safe failure.

**Failure behavior (design §3 step 2):** a ``404`` (the external id exists in
no registered system of record), a ``409`` (ambiguous across systems of
record), a ``5xx``/timeout or any transport error is a **transient** failure
(``503 DependencyUnavailable`` → SQS redelivery → DLQ after 5). Unlike the
order read (a 404 there is permanent — the order no longer exists), a
resolution 404 is transient: the customer may be registered by the time the
message is redriven. **No project is ever written for an unresolvable
customer** — never a phantom project.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable

from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = ["PartyAccountClient", "PartyAccountTransport"]

logger = logging.getLogger(__name__)

_TIMEOUT_S = 5.0
_MAX_RESPONSE_BYTES = 1024 * 1024

#: The resolution path prefix (contract › party-account
#: ``/galaxy/party-account/v1/reference/{resourceType}/{externalId}``). The
#: resourceType enum is lowercase (``customer``) — the delivered party-account
#: service rejects any other casing.
_REFERENCE_PATH = "/galaxy/party-account/v1/reference/customer/"


@runtime_checkable
class PartyAccountTransport(Protocol):
    """The HTTP surface :class:`PartyAccountClient` uses (injectable for
    tests)."""

    def get(self, *, url: str, headers: dict[str, str]) -> tuple[int, bytes]: ...


class PartyAccountClient:
    """The bounded party-account customer-reference resolution client."""

    def __init__(
        self,
        *,
        base_url: str,
        token_provider: Callable[[], str] | None = None,
        transport: PartyAccountTransport | None = None,
    ) -> None:
        parts = urllib.parse.urlsplit(base_url)
        if parts.scheme not in ("https", "http") or not parts.hostname:
            raise ValueError("PARTY_ACCOUNT_BASE_URL must be an absolute http(s) URL")
        self._base = base_url.rstrip("/")
        self._token_provider = token_provider
        self._transport: PartyAccountTransport = (
            transport if transport is not None else _UrllibTransport()
        )

    def resolve_customer(self, external_id: str) -> tuple[str, str | None]:
        """Resolve one customer reference by its external id.

        Returns the resolved ``Customer``'s **canonical** ``externalId`` (the
        ``ExternalIdentifier`` entry typed ``Customer`` — the registry's
        authoritative key) and its ``name`` (or ``None``).

        Every failure — 404 (not registered), 409 (ambiguous), 5xx, timeout,
        connection error, malformed body — is a **transient**
        ``503 DependencyUnavailable`` (→ redelivery → DLQ); the caller never
        writes a project for an unresolvable customer.
        """
        if not isinstance(external_id, str) or not external_id:
            # Defensive: the projection only calls with a non-empty reference.
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="externalId must be a non-empty string",
            )

        token = (
            self._token_provider()
            if self._token_provider is not None
            else _default_token_provider()()
        )
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        url = f"{self._base}{_REFERENCE_PATH}{urllib.parse.quote(external_id, safe='')}"
        try:
            status, body = self._transport.get(url=url, headers=headers)
        except Exception as exc:  # noqa: BLE001 — any transport error is an
            # outage: the error names only the exception type.
            logger.warning(
                "party-account resolution failed",
                extra={"failure": type(exc).__name__},
            )
            raise _unavailable() from None
        if status == 404:
            # Not registered in any system of record — TRANSIENT (design §3
            # step 2): the customer may be registered by redelivery time.
            logger.warning(
                "party-account resolution: customer not registered",
                extra={"upstream_status": 404},
            )
            raise _unavailable()
        if status == 409:
            # Ambiguous across systems of record — TRANSIENT (no row is ever
            # picked arbitrarily).
            logger.warning(
                "party-account resolution: reference ambiguous",
                extra={"upstream_status": 409},
            )
            raise _unavailable()
        if status != 200:
            # 5xx, 3xx, 401/403 (own-token misconfiguration or a Cedar deny)
            # — all transient; the response carries no upstream detail.
            logger.warning(
                "party-account resolution failed",
                extra={"upstream_status": status // 100},
            )
            raise _unavailable()
        try:
            data: Any = json.loads(body)
            if not isinstance(data, dict):
                raise TypeError("body is not a JSON object")
        except (ValueError, TypeError) as exc:
            logger.warning("party-account returned a malformed body")
            raise _unavailable() from exc
        return _canonical_customer(data)


def _canonical_customer(customer: dict[str, Any]) -> tuple[str, str | None]:
    """The resolved ``Customer`` resource's canonical external id + name.

    ``externalId`` is the TMF630 ``ExternalIdentifier`` array; the canonical
    entry is the one typed ``Customer`` (the delivered party-account
    projection emits exactly one). A response without a usable identifier is
    a malformed resolution — transient, never invented.
    """
    identifiers = customer.get("externalId")
    if isinstance(identifiers, list):
        canonical: str | None = None
        fallback: str | None = None
        for entry in identifiers:
            if not isinstance(entry, dict):
                continue
            identifier = entry.get("id")
            if not isinstance(identifier, str) or not identifier:
                continue
            if entry.get("externalIdentifierType") == "Customer":
                canonical = identifier
                break
            if fallback is None:
                fallback = identifier
        external_id = canonical or fallback
    else:
        external_id = None
    if external_id is None:
        logger.warning("party-account returned a customer without an externalId")
        raise _unavailable()
    name = customer.get("name")
    return external_id, name if isinstance(name, str) and name else None


class _UrllibTransport:
    """The default ``urllib`` transport (5 s timeout, bounded response, no
    retries)."""

    def get(self, *, url: str, headers: dict[str, str]) -> tuple[int, bytes]:
        request = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=_TIMEOUT_S) as response:
                body = response.read(_MAX_RESPONSE_BYTES + 1)
                if len(body) > _MAX_RESPONSE_BYTES:
                    raise ValueError("response too large")
                return int(response.status), body
        except urllib.error.HTTPError as exc:
            raw = exc.read(_MAX_RESPONSE_BYTES) if exc.fp else b""
            return int(exc.code), raw


def _unavailable() -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="DependencyUnavailable",
        message="Customer reference resolution is unavailable; the trigger will be retried",
    )


def _default_token_provider() -> Callable[[], str]:
    """The component's M2M token (the dedicated publisher client —
    ADR-0003/0004)."""
    from project_management import m2m

    return m2m.m2m_token_provider()
