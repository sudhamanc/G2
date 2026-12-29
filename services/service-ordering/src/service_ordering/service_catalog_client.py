"""Service-catalog reads and evaluation (design §4, D4/ADR-0015 — task 4.1).

``POST {GALAXY_SERVICE_CATALOG_API_URL}/decompositionEvaluation`` (the single
rule-evaluation seam — the endpoint selects the single ``active`` rule version
of the cited product specification version and returns ordered results) and
``GET /serviceSpecification/{id}`` (the ``fulfillable`` check) with the
component's own M2M token (reads and evaluation are auth-only; the
service-catalog ``GALAXY_AUTH_AUDIENCE`` gains the client id additively). The
base URL is fixed stack configuration — never derived from request data (no
SSRF surface, T-8).

- **Cache:** a plain per-warm-environment TTL dict keyed by the referenced
  **service specification id** (``{spec_id: (expiry, resource)}``), TTL
  **60 s** — active specs are immutable in place, so the only staleness risk
  is a spec activated within the last 60 s (bounded by the TTL, acceptable at
  showcase scale). **Negative results are never cached** (a failure must not
  stick). The evaluation is **not** cached (its result depends on the item's
  characteristics and sites).
- **Timeouts and retries:** connect 2 s / read 10 s per call; **no retries in
  the request path** (retry ownership is layered, AGENTS.md §2.4).
- **503 mapping:** connection error, timeout, 5xx, or an unexpected status
  (including 401/403 — our own token misconfiguration, treated as
  unavailable) → ``503 DependencyUnavailable``; **nothing is stored**
  (evaluation runs before the transaction). A dependency **404** is *not* an
  outage: the referenced service specification does not exist → ``404``.
"""

from __future__ import annotations

import http.client
import json
import logging
import time
from collections.abc import Callable
from typing import Any, Protocol
from urllib.parse import quote, urlsplit

from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = ["CACHE_TTL_S", "ServiceCatalogClient", "ServiceCatalogTransport"]

logger = logging.getLogger(__name__)

#: The per-warm-environment cache TTL (design §4 — resolves HLD Open
#: Question 3: keyed by service specification id).
CACHE_TTL_S = 60.0

_CONNECT_TIMEOUT_S = 2.0
_READ_TIMEOUT_S = 10.0
_MAX_RESPONSE_BYTES = 1024 * 1024


class ServiceCatalogTransport(Protocol):
    """The HTTP surface :class:`ServiceCatalogClient` uses (injectable for
    tests)."""

    def request(
        self,
        *,
        method: str,
        path: str,
        headers: dict[str, str],
        body: str | None = None,
    ) -> tuple[int, bytes]: ...


class ServiceCatalogClient:
    """The bounded service-catalog client with the per-spec TTL cache."""

    def __init__(
        self,
        *,
        base_url: str,
        token_provider: Callable[[], str] | None = None,
        transport: ServiceCatalogTransport | None = None,
        cache_ttl_s: float = CACHE_TTL_S,
    ) -> None:
        parts = urlsplit(base_url)
        if parts.scheme not in ("https", "http") or not parts.hostname:
            raise ValueError(
                "GALAXY_SERVICE_CATALOG_API_URL must be an absolute http(s) URL"
            )
        self._secure = parts.scheme == "https"
        self._host = parts.hostname
        self._port = parts.port or (443 if self._secure else 80)
        self._base_path = parts.path.rstrip("/")
        self._token_provider = token_provider
        self._transport: ServiceCatalogTransport = (
            transport
            if transport is not None
            else _BoundedTransport(
                host=self._host,
                port=self._port,
                secure=self._secure,
                connect_timeout_s=_CONNECT_TIMEOUT_S,
                read_timeout_s=_READ_TIMEOUT_S,
                max_bytes=_MAX_RESPONSE_BYTES,
            )
        )
        self._cache_ttl_s = cache_ttl_s
        # Per-warm-environment TTL cache keyed by service specification id.
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}

    def reset_cache(self) -> None:
        """Drop the specification cache (test isolation)."""
        self._cache.clear()

    def evaluate(
        self,
        *,
        product_specification_version_id: str,
        characteristics: dict[str, Any],
        sites: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """The rule evaluation for one product order item (D4).

        The request is bounded by the catalog's own contract limits (≤ 100
        characteristics, ≤ 100 sites, ≤ 64 KB — design › Security); the
        endpoint returns the outcome (``MATCHED`` / ``NO_APPLICABLE_RULE`` /
        ``NO_ACTIVE_RULE``) with the ordered results and the rule version
        stamped. The same 503/404 mapping as the specification read.
        """
        payload = json.dumps(
            {
                "productSpecificationVersionId": product_specification_version_id,
                "characteristics": characteristics,
                "sites": sites,
            }
        )
        if len(payload.encode("utf-8")) > 64 * 1024:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="decomposition evaluation request exceeds the 64 KB bound",
            )
        status, body = self._request(
            method="POST",
            path="/decompositionEvaluation",
            payload=payload,
            what="evaluation",
        )
        if status != 200:
            self._raise_for_status(status, what="evaluation")
        return self._parse(body, what="evaluation")

    def get_specification(self, specification_id: str) -> dict[str, Any]:
        """The referenced service specification (the ``fulfillable`` check).

        A successful read is cached for :data:`CACHE_TTL_S`; **negative
        results are never cached**.
        """
        encoded = _encode_segment(specification_id)
        if encoded is None:
            raise _not_found(specification_id)
        cached = self._cache.get(encoded)
        if cached is not None and cached[0] > time.monotonic():
            return cached[1]

        status, body = self._request(
            method="GET",
            path=f"/serviceSpecification/{encoded}",
            payload=None,
            what="specification",
        )
        if status == 404:
            raise _not_found(specification_id)
        if status != 200:
            self._raise_for_status(status, what="specification")
        spec = self._parse(body, what="specification")
        self._cache[encoded] = (time.monotonic() + self._cache_ttl_s, spec)
        return spec

    # -- shared request path ------------------------------------------------

    def _request(
        self, *, method: str, path: str, payload: str | None, what: str
    ) -> tuple[int, bytes]:
        token = (
            self._token_provider()
            if self._token_provider is not None
            else _default_token_provider()()
        )
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        try:
            return self._transport.request(
                method=method,
                path=f"{self._base_path}{path}",
                headers=headers,
                body=payload,
            )
        except Exception as exc:  # noqa: BLE001 — any transport error is an
            # outage (T-18): the error names only the exception type.
            logger.warning(
                "service-catalog %s failed", what, extra={"failure": type(exc).__name__}
            )
            raise _unavailable() from None

    @staticmethod
    def _raise_for_status(status: int, *, what: str) -> None:
        # 5xx, 3xx, 401/403 (own-token misconfiguration) — all treated as
        # unavailable (T-18); the response carries no upstream detail.
        logger.warning(
            "service-catalog %s failed", what, extra={"upstream_status": status // 100}
        )
        raise _unavailable()

    @staticmethod
    def _parse(body: bytes, *, what: str) -> dict[str, Any]:
        try:
            data: Any = json.loads(body)
            if not isinstance(data, dict):
                raise TypeError("body is not a JSON object")
        except (ValueError, TypeError) as exc:
            logger.warning("service-catalog returned a malformed %s body", what)
            raise _unavailable() from exc
        return data


def _encode_segment(value: str) -> str | None:
    """The percent-encoded URL segment for a specification id (the same
    TM-SO-02 posture as the product-order client: a non-UUID value is
    refused, a valid one is encoded with ``safe=''``)."""
    from service_ordering.domain import canonical_product_order_id

    canonical = canonical_product_order_id(value)
    if canonical is None:
        return None
    return quote(canonical, safe="")


def _not_found(specification_id: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.NOT_FOUND,
        message=f"service specification '{specification_id}' does not exist",
    )


def _unavailable() -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="DependencyUnavailable",
        message=(
            "Service catalog is unavailable; decomposition not run, retry the trigger"
        ),
    )


class _BoundedTransport:
    """The default ``http.client`` transport (connect 2 s / read 10 s, bounded
    response, no retries)."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        secure: bool,
        connect_timeout_s: float,
        read_timeout_s: float,
        max_bytes: int,
    ) -> None:
        self._host = host
        self._port = port
        self._secure = secure
        self._connect = connect_timeout_s
        self._read = read_timeout_s
        self._max = max_bytes

    def request(
        self,
        *,
        method: str,
        path: str,
        headers: dict[str, str],
        body: str | None = None,
    ) -> tuple[int, bytes]:
        cls = (
            http.client.HTTPSConnection if self._secure else http.client.HTTPConnection
        )
        conn = cls(self._host, self._port, timeout=self._connect)
        try:
            conn.request(method, path, body=body, headers=headers)
            if conn.sock is not None:
                # A service that has been idle needs seconds before the first byte,
                # so the header wait has the read budget, not the connect timeout.
                conn.sock.settimeout(self._read)
            response = conn.getresponse()
            status = response.status
            if status != 200:
                return status, b""
            deadline = time.monotonic() + self._read
            chunks: list[bytes] = []
            size = 0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                if conn.sock is not None:
                    conn.sock.settimeout(remaining)
                chunk = response.read(65536)
                if not chunk:
                    break
                size += len(chunk)
                if size > self._max:
                    raise ValueError("response too large")
                chunks.append(chunk)
            return status, b"".join(chunks)
        finally:
            conn.close()


def _default_token_provider() -> Callable[[], str]:
    """The component's M2M token (one client, three audiences — D4/ADR-0015)."""
    from service_ordering import m2m

    return m2m.m2m_token_provider()
