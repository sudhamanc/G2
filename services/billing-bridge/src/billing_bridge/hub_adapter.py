"""The integration-hub seam + the registry/catalog resolution clients
(design §4, D4/D5/D12 — task 4.1).

This module is the **only** code that touches the hub and the product catalog:
the only outbound targets are the fixed ``GALAXY_HUB_URL`` and
``GALAXY_PRODUCT_CATALOG_URL`` from stack config — **no caller-supplied URL is
ever fetched** (threat-model 5).

Three clients:

1. :class:`HttpHubSeam` — the dispatch seam (design §4.1): ``invoke`` →
   :class:`ConnectorResult` (``completed``/``accepted``/``failed``) and
   ``poll_status`` → :class:`PollResult`` (``confirmed``/``pending``/
   ``failed``), against ``POST {GALAXY_HUB_URL}/invoke`` and ``/poll`` with
   the dedicated M2M bearer. The hub applies the registry entry's timeout,
   rate limit and SSRF guard and forwards the caller's idempotency key.
2. :class:`RegistryResolver` — the billing-system resolution client (D4):
   ``GET {GALAXY_HUB_URL}/tmf-api/integrationHubManagement/v5/
   integrationSystem?kind=billing`` with the bridge's M2M bearer, cached
   in-memory for ``GALAXY_BILLING_SYSTEM_CACHE_SECONDS`` (default 30 s).
   Zero live entries → the caller rejects 400 ``BillingSystemNotRegistered``;
   more than one → 400 ``AmbiguousBillingSystem``; hub unreachable with no
   cached resolution → 503.
3. :class:`CatalogClient` — the billability read (D12):
   ``GET {GALAXY_PRODUCT_CATALOG_URL}/tmf-api/productCatalogManagement/v5/
   productSpecification/{id}`` with the M2M bearer (reads are auth-only),
   cached in-memory (immutable versioned catalog data — AGENTS.md §5).

The HTTP layer is injectable (:class:`Transport`) so unit tests drive every
outcome with a fake — no network, no AWS.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

__all__ = [
    "DEFAULT_HUB_TIMEOUT_S",
    "HUB_TIMEOUT_ENV",
    "START_CHARGE_OPERATION",
    "STOP_CHARGE_OPERATION",
    "CatalogClient",
    "CatalogUnavailableError",
    "ConnectorError",
    "ConnectorResult",
    "HttpHubSeam",
    "HubSeam",
    "PollResult",
    "RegistryResolver",
    "RegistryUnavailableError",
    "Transport",
]

#: The registry entry's operation ids for the billing system (design §4.2).
START_CHARGE_OPERATION = "startCharge"
STOP_CHARGE_OPERATION = "stopCharge"

#: The seam's read timeout (seconds) and its environment override — the
#: timeout budget must leave headroom below the calling function's timeout
#: (the inventory-sync REV-IS-4 pattern).
HUB_TIMEOUT_ENV = "GALAXY_HUB_TIMEOUT_S"
DEFAULT_HUB_TIMEOUT_S = 10.0

#: The registry-resolution cache window (D4; design §12).
CACHE_SECONDS_ENV = "GALAXY_BILLING_SYSTEM_CACHE_SECONDS"
DEFAULT_CACHE_SECONDS = 30.0

#: The hub management path for the registry list (contract › integration-hub).
_REGISTRY_LIST_PATH = "/tmf-api/integrationHubManagement/v5/integrationSystem"

#: The product-catalog path for one specification version (contract ›
#: product-catalog).
_CATALOG_SPEC_PATH = "/tmf-api/productCatalogManagement/v5/productSpecification"


@dataclass(frozen=True)
class ConnectorError:
    """A connector failure (the hub's classification — design §3.5).

    ``retryable`` is the §3.5 predicate: connection errors, read timeouts,
    HTTP 429, 5xx and hub-unavailable are retryable; HTTP 4xx (including the
    simulator's reject-scenario vendor 409) is permanent.
    """

    retryable: bool
    code: str | None
    message: str


@dataclass(frozen=True)
class ConnectorResult:
    """The invoke outcome: ``completed`` (the billing system applied and
    confirmed — the sync charge stop), ``accepted`` (dispatch established,
    confirmation pending — callback or poll) or ``failed`` (carries the
    classified :class:`ConnectorError`)."""

    status: Literal["completed", "accepted", "failed"]
    external_ref: str | None
    data: dict[str, Any] | None
    error: ConnectorError | None


@dataclass(frozen=True)
class PollResult:
    """The status-poll outcome (the sweeper's polling fallback)."""

    status: Literal["confirmed", "pending", "failed"]
    data: dict[str, Any] | None
    confirmed_at: str | None


@runtime_checkable
class Transport(Protocol):
    """The HTTP surface the clients use (injectable for tests)."""

    def request(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        body: str | None,
        timeout_s: float,
    ) -> tuple[int, str]: ...


class _UrllibTransport:
    """The default transport: ``urllib.request`` (no new dependency).
    Redirects are not followed (the hub is a fixed stack-config URL)."""

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(
            self,
            req: urllib.request.Request,
            fp: Any,
            code: int,
            msg: str,
            headers: Any,
            newurl: str,
        ) -> None:
            return None

    def request(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        body: str | None,
        timeout_s: float,
    ) -> tuple[int, str]:
        request = urllib.request.Request(
            url,
            data=body.encode("utf-8") if body is not None else None,
            headers=headers,
            method=method,
        )
        opener = urllib.request.build_opener(self._NoRedirect)
        try:
            with opener.open(request, timeout=timeout_s) as response:
                return int(response.status), response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            return int(exc.code), raw


def _timeout_s() -> float:
    raw = os.environ.get(HUB_TIMEOUT_ENV, "")
    if not raw:
        return DEFAULT_HUB_TIMEOUT_S
    try:
        return float(raw)
    except ValueError as exc:
        raise RuntimeError(
            f"{HUB_TIMEOUT_ENV} must be a number of seconds, got {raw!r}"
        ) from exc


def _hub_error(status: int, raw: str) -> ConnectorError:
    """Classify an HTTP failure into the §3.5 predicate."""
    message = f"hub call failed (HTTP {status})"
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            detail = parsed.get("message") or parsed.get("reason")
            if isinstance(detail, str) and detail:
                message = detail[:500]
    except json.JSONDecodeError:
        pass
    retryable = status == 429 or status >= 500 or status == 0
    return ConnectorError(
        retryable=retryable, code=f"hub-http-{status}", message=message
    )


@runtime_checkable
class HubSeam(Protocol):
    """The hub seam contract (design §4/D5)."""

    def invoke(
        self,
        *,
        system_id: str,
        operation: str,
        payload: dict[str, Any],
        idempotency_key: str,
        correlation_id: str,
    ) -> ConnectorResult: ...

    def poll_status(
        self,
        *,
        system_id: str,
        operation: str,
        external_ref: str,
        correlation_id: str,
    ) -> PollResult: ...


class HttpHubSeam:
    """The real hub's REST API seam (design §4.1).

    ``POST {GALAXY_HUB_URL}/invoke`` and ``POST {GALAXY_HUB_URL}/poll`` with
    the M2M bearer (the hub authenticates billing-bridge's dedicated client);
    the fixed base URL is stack config — no caller-supplied URL is ever
    fetched (threat-model 5). A hub 5xx/unavailable is a **retryable**
    connector failure returned as a result, never an exception.
    """

    def __init__(
        self,
        *,
        base_url: str,
        token_provider: Callable[[], str] | None = None,
        timeout_s: float | None = None,
        transport: Transport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._token_provider = token_provider
        self._timeout_s = timeout_s if timeout_s is not None else _timeout_s()
        self._transport: Transport = (
            transport if transport is not None else _UrllibTransport()
        )

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        if not self._base_url:
            raise RuntimeError("GALAXY_HUB_URL is required for the hub seam")
        headers = {"Content-Type": "application/json"}
        if self._token_provider is not None:
            headers["Authorization"] = f"Bearer {self._token_provider()}"
        status, raw = self._transport.request(
            method="POST",
            url=f"{self._base_url}{path}",
            headers=headers,
            body=json.dumps(body),
            timeout_s=self._timeout_s,
        )
        if not 200 <= status < 300:
            error = _hub_error(status, raw)
            return {
                "status": "failed",
                "error": {
                    "retryable": error.retryable,
                    "code": error.code,
                    "message": error.message,
                },
            }
        try:
            parsed: Any = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    @staticmethod
    def _error_of(raw: Any) -> ConnectorError | None:
        if not isinstance(raw, dict):
            return None
        return ConnectorError(
            retryable=bool(raw.get("retryable", False)),
            code=raw.get("code") if isinstance(raw.get("code"), str) else None,
            message=str(raw.get("message", "")),
        )

    def invoke(
        self,
        *,
        system_id: str,
        operation: str,
        payload: dict[str, Any],
        idempotency_key: str,
        correlation_id: str,
    ) -> ConnectorResult:
        raw = self._post(
            "/invoke",
            {
                "systemId": system_id,
                "operation": operation,
                "payload": payload,
                "idempotencyKey": idempotency_key,
                "correlationId": correlation_id,
            },
        )
        status = str(raw.get("status", "failed"))
        if status not in ("completed", "accepted", "failed"):
            status = "failed"
        external_ref = raw.get("externalRef")
        data = raw.get("data")
        return ConnectorResult(
            status=status,  # type: ignore[arg-type]
            external_ref=str(external_ref) if external_ref else None,
            data=data if isinstance(data, dict) else None,
            error=self._error_of(raw.get("error")),
        )

    def poll_status(
        self,
        *,
        system_id: str,
        operation: str,
        external_ref: str,
        correlation_id: str,
    ) -> PollResult:
        raw = self._post(
            "/poll",
            {
                "systemId": system_id,
                "operation": operation,
                "externalRef": external_ref,
                "correlationId": correlation_id,
            },
        )
        status = str(raw.get("status", "pending"))
        if status not in ("confirmed", "pending", "failed"):
            status = "pending"
        confirmed_at = raw.get("confirmedAt")
        data = raw.get("data")
        return PollResult(
            status=status,  # type: ignore[arg-type]
            data=data if isinstance(data, dict) else None,
            confirmed_at=str(confirmed_at) if confirmed_at else None,
        )


class RegistryUnavailableError(Exception):
    """The hub registry could not be reached (and no cached resolution
    exists) — the caller maps it to a retryable TMF 503 (D4)."""


class RegistryResolver:
    """The billing-system resolution client (D4).

    ``GET …/integrationSystem?kind=billing`` with the bridge's M2M bearer;
    the result (the list of live entries — possibly empty) is cached
    in-memory for ``GALAXY_BILLING_SYSTEM_CACHE_SECONDS`` (default 30 s —
    registry entries change rarely; the demo's simulator→live flip is
    reflected within one cache window). A hub failure raises
    :class:`RegistryUnavailableError`; the caller falls back to the cached
    resolution when one exists, else fails closed with a 503.
    """

    def __init__(
        self,
        *,
        base_url: str,
        token_provider: Callable[[], str] | None = None,
        timeout_s: float | None = None,
        transport: Transport | None = None,
        cache_seconds: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._token_provider = token_provider
        self._timeout_s = timeout_s if timeout_s is not None else _timeout_s()
        self._transport: Transport = (
            transport if transport is not None else _UrllibTransport()
        )
        if cache_seconds is not None:
            self._cache_seconds = cache_seconds
        else:
            raw = os.environ.get(CACHE_SECONDS_ENV, "")
            try:
                self._cache_seconds = float(raw) if raw else DEFAULT_CACHE_SECONDS
            except ValueError:
                self._cache_seconds = DEFAULT_CACHE_SECONDS
        self._clock = clock
        self._cached: tuple[float, list[dict[str, Any]]] | None = None

    def reset_cache(self) -> None:
        """Drop the cached resolution (test teardown)."""
        self._cached = None

    def resolve(self) -> list[dict[str, Any]]:
        """The live registry entries of kind ``billing`` (cached)."""
        cached = self._cached
        if cached is not None and self._clock() - cached[0] < self._cache_seconds:
            return cached[1]
        if not self._base_url:
            raise RegistryUnavailableError("GALAXY_HUB_URL is required")
        headers: dict[str, str] = {}
        if self._token_provider is not None:
            headers["Authorization"] = f"Bearer {self._token_provider()}"
        url = f"{self._base_url}{_REGISTRY_LIST_PATH}?kind=billing&limit=1000"
        try:
            status, raw = self._transport.request(
                method="GET",
                url=url,
                headers=headers,
                body=None,
                timeout_s=self._timeout_s,
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if cached is not None:
                # D4: the cache absorbs hub blips — a stale resolution is
                # better than failing closed when one exists.
                return cached[1]
            raise RegistryUnavailableError(
                f"hub registry unreachable: {type(exc).__name__}"
            ) from exc
        if not 200 <= status < 300:
            if cached is not None:
                return cached[1]
            raise RegistryUnavailableError(f"hub registry answered HTTP {status}")
        try:
            parsed: Any = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RegistryUnavailableError(
                "hub registry answered malformed JSON"
            ) from exc
        entries = parsed.get("integrationSystem") if isinstance(parsed, dict) else None
        if not isinstance(entries, list):
            raise RegistryUnavailableError("hub registry answered an unexpected shape")
        resolved = [entry for entry in entries if isinstance(entry, dict)]
        self._cached = (self._clock(), resolved)
        return resolved


class CatalogUnavailableError(Exception):
    """The product catalog could not be reached — the caller maps it to a
    retryable TMF 503 (D12)."""


class CatalogClient:
    """The billability read client (D12).

    ``GET {GALAXY_PRODUCT_CATALOG_URL}/…/productSpecification/{id}`` with the
    M2M bearer (reads are auth-only). Resolved specifications are cached
    in-memory (immutable versioned catalog data — AGENTS.md §5). A missing
    specification resolves to ``None`` (the caller rejects 400
    ``UnresolvableProductSpecification``); an unreachable catalog raises
    :class:`CatalogUnavailableError` (the caller fails closed with a 503).
    """

    def __init__(
        self,
        *,
        base_url: str,
        token_provider: Callable[[], str] | None = None,
        timeout_s: float | None = None,
        transport: Transport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._token_provider = token_provider
        self._timeout_s = timeout_s if timeout_s is not None else _timeout_s()
        self._transport: Transport = (
            transport if transport is not None else _UrllibTransport()
        )
        self._cache: dict[str, dict[str, Any] | None] = {}

    def reset_cache(self) -> None:
        """Drop the cached specifications (test teardown)."""
        self._cache.clear()

    def get_product_specification(self, spec_id: str) -> dict[str, Any] | None:
        """The specification version, or None when it does not exist."""
        if spec_id in self._cache:
            return self._cache[spec_id]
        if not self._base_url:
            raise CatalogUnavailableError(
                "GALAXY_PRODUCT_CATALOG_URL is required for the billability read"
            )
        headers: dict[str, str] = {}
        if self._token_provider is not None:
            headers["Authorization"] = f"Bearer {self._token_provider()}"
        # SEC-01: the submitter-supplied spec id is percent-encoded into the
        # path segment (safe="" encodes '/', '?', '#', …) so a traversal- or
        # query-shaped id cannot steer the M2M-authenticated GET to a
        # different path on the catalog host. Legitimate ids (UUIDs/slugs)
        # are unchanged by the encoding.
        url = f"{self._base_url}{_CATALOG_SPEC_PATH}/{urllib.parse.quote(spec_id, safe='')}"
        try:
            status, raw = self._transport.request(
                method="GET",
                url=url,
                headers=headers,
                body=None,
                timeout_s=self._timeout_s,
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise CatalogUnavailableError(
                f"product catalog unreachable: {type(exc).__name__}"
            ) from exc
        if status == 404:
            self._cache[spec_id] = None
            return None
        if not 200 <= status < 300:
            raise CatalogUnavailableError(f"product catalog answered HTTP {status}")
        try:
            parsed: Any = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise CatalogUnavailableError(
                "product catalog answered malformed JSON"
            ) from exc
        if not isinstance(parsed, dict):
            raise CatalogUnavailableError(
                "product catalog answered an unexpected shape"
            )
        self._cache[spec_id] = parsed
        return parsed
