"""The service-catalog client (published pattern resolution).

Resolves a service item's service spec → attached **published** fulfillment
pattern version (immutable; cached in-memory per execution environment — a
newly published version drives new plans with no redeployment, in-flight
plans keep their version, stamped at build time). M2M-authenticated read
(the orchestration M2M client; the ServiceCatalog stack's audience gains it
additively). The base URL is fixed stack configuration — never derived from
request data (no SSRF surface).

Resolution path (the delivered service-catalog contract):

1. ``GET /serviceSpecification/{id}`` → ``fulfillmentPatternRef.id`` (the
   spec's single attached pattern version; attach requires the pattern to be
   ``published``, so a missing ref or a non-published version is a catalog
   state conflict, not an outage);
2. ``GET /fulfillmentPattern/{id}`` → the version with ``version``,
   ``lifecycleStatus`` and ``steps`` (published and retired versions stay
   readable by id forever, so in-flight plans keep resolving).

**Cache:** a plain per-warm-environment TTL dict (60 s, the delivered
service-ordering precedent) keyed by resource id — published versions are
immutable, so the only staleness risk is a spec's pattern ref re-attached
within the last 60 s (bounded by the TTL, acceptable at showcase scale).
**Negative results are never cached.** **Timeouts:** connect 2 s / read
**20 s** per call (m-1353 — the m-1255/226305b1 cold-chain budget; the
header wait carries it), no retries in the request path (retry ownership
is layered).
**503 mapping:** connection error, timeout, 5xx or an unexpected status
(including 401/403 — our own token misconfiguration) → ``503
DependencyUnavailable``; a dependency **404** is *not* an outage → ``404``.
"""

from __future__ import annotations

import http.client
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import quote, urlsplit

from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = ["CACHE_TTL_S", "CatalogClient", "CatalogTransport", "ResolvedPattern"]

logger = logging.getLogger(__name__)

#: The per-warm-environment cache TTL (the delivered service-ordering
#: precedent — published versions are immutable).
CACHE_TTL_S = 60.0

_CONNECT_TIMEOUT_S = 2.0
#: The cold-chain read budget (m-1353; the m-1255/226305b1 hub_client
#: precedent): a cold upstream chain (API GW → cold Lambda init ~1.4 s →
#: DSQL connect → processing) exceeds the old 5 s budget, so the first
#: plan-build read after idle timed out and the coordinator fell back to
#: SQS redelivery (10+ min to build). 20 s absorbs the cold chain with
#: headroom, far inside the coordinator's retry cadence. The header wait
#: carries this budget too (the connect timeout applies to the TCP connect
#: only — see ``_BoundedTransport.request``).
_READ_TIMEOUT_S = 20.0
_MAX_RESPONSE_BYTES = 1024 * 1024


@dataclass(frozen=True)
class ResolvedPattern:
    """The published pattern a service specification resolves to: the
    version stamped on every plan item at build time (an in-flight plan
    keeps its version — D1) and the ``{dslVersion, steps}`` document the
    shared expander consumes."""

    pattern_id: str
    version: int
    document: dict[str, Any]
    lifecycle_status: str


class CatalogTransport(Protocol):
    """The HTTP surface :class:`CatalogClient` uses (injectable for tests)."""

    def request(
        self,
        *,
        method: str,
        path: str,
        headers: dict[str, str],
        body: str | None = None,
    ) -> tuple[int, bytes]: ...


class CatalogClient:
    """The bounded service-catalog client with the per-resource TTL cache."""

    def __init__(
        self,
        *,
        base_url: str,
        token_provider: Any | None = None,
        transport: CatalogTransport | None = None,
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
        self._transport: CatalogTransport = (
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
        # Per-warm-environment TTL caches keyed by resource id.
        self._spec_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._pattern_cache: dict[str, tuple[float, dict[str, Any]]] = {}

    def reset_cache(self) -> None:
        """Drop the caches (test isolation)."""
        self._spec_cache.clear()
        self._pattern_cache.clear()

    def get_specification(self, specification_id: str) -> dict[str, Any]:
        """The referenced service specification (with its
        ``fulfillmentPatternRef``)."""
        encoded = _encode_segment(specification_id)
        if encoded is None:
            raise _not_found("service specification", specification_id)
        cached = self._spec_cache.get(encoded)
        if cached is not None and cached[0] > time.monotonic():
            return cached[1]
        status, body = self._request(
            method="GET",
            path=f"/serviceSpecification/{encoded}",
            payload=None,
            what="specification",
        )
        if status == 404:
            raise _not_found("service specification", specification_id)
        if status != 200:
            self._raise_for_status(status, what="specification")
        spec = self._parse(body, what="specification")
        self._spec_cache[encoded] = (time.monotonic() + self._cache_ttl_s, spec)
        return spec

    def get_pattern(self, pattern_id: str) -> dict[str, Any]:
        """One pattern version (full document — published and retired
        versions stay readable by id forever)."""
        encoded = _encode_segment(pattern_id)
        if encoded is None:
            raise _not_found("fulfillment pattern", pattern_id)
        cached = self._pattern_cache.get(encoded)
        if cached is not None and cached[0] > time.monotonic():
            return cached[1]
        status, body = self._request(
            method="GET",
            path=f"/fulfillmentPattern/{encoded}",
            payload=None,
            what="pattern",
        )
        if status == 404:
            raise _not_found("fulfillment pattern", pattern_id)
        if status != 200:
            self._raise_for_status(status, what="pattern")
        pattern = self._parse(body, what="pattern")
        self._pattern_cache[encoded] = (time.monotonic() + self._cache_ttl_s, pattern)
        return pattern

    def resolve_published_pattern(self, specification_id: str) -> ResolvedPattern:
        """The spec's attached **published** pattern version (D1).

        A missing reference or a non-published version is a catalog state
        conflict (the attach gate guarantees ``published``, so either means
        the catalog data does not support a plan) — never an outage.
        """
        spec = self.get_specification(specification_id)
        ref = spec.get("fulfillmentPatternRef") or {}
        pattern_id = ref.get("id")
        if not isinstance(pattern_id, str) or not pattern_id:
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                message=(
                    f"service specification '{specification_id}' has no attached "
                    "fulfillment pattern; a plan needs a published pattern version"
                ),
            )
        pattern = self.get_pattern(pattern_id)
        status = str(pattern.get("lifecycleStatus", ""))
        if status != "published":
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                message=(
                    f"fulfillment pattern '{pattern_id}' is '{status}'; only a "
                    "published version can drive a plan"
                ),
            )
        version = pattern.get("version")
        if not isinstance(version, int):
            raise _unavailable()  # a malformed catalog body is an outage
        document = {
            "dslVersion": pattern.get("dslVersion", "1.0"),
            "steps": pattern.get("steps") or [],
        }
        return ResolvedPattern(
            pattern_id=str(pattern_id),
            version=version,
            document=document,
            lifecycle_status=status,
        )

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
            # outage: the error names only the exception type.
            logger.warning(
                "service-catalog %s failed", what, extra={"failure": type(exc).__name__}
            )
            raise _unavailable() from None

    @staticmethod
    def _raise_for_status(status: int, *, what: str) -> None:
        # 5xx, 3xx, 401/403 (own-token misconfiguration) — all treated as
        # unavailable; the response carries no upstream detail.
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
    """The percent-encoded URL segment for a resource id (``safe=''`` — every
    reserved character is encoded, so no path traversal is possible; an empty
    value is refused)."""
    if not value:
        return None
    return quote(value, safe="")


def _not_found(kind: str, resource_id: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.NOT_FOUND,
        message=f"{kind} '{resource_id}' does not exist",
    )


def _unavailable() -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="DependencyUnavailable",
        message="Service catalog is unavailable; plan building not run, retry the trigger",
    )


class _BoundedTransport:
    """The default ``http.client`` transport (connect 2 s, bounded response,
    no retries). The read budget governs the response-HEADER wait and the
    body read (m-1353, the 226305b1 precedent): a cold upstream chain takes
    seconds before the first byte, so the connect timeout would otherwise
    cut the header wait at 2 s."""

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
            # The response-header wait is part of the READ budget (m-1353):
            # a cold chain (API GW → cold Lambda init → DSQL connect →
            # processing) takes seconds before the first byte, and the
            # connect timeout would otherwise cut it at 2 s.
            if conn.sock is not None:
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


def _default_token_provider() -> Any:
    """The component's M2M token (one client, three audiences — D14)."""
    from orchestration import m2m

    return m2m.m2m_token_provider()
