"""Catalog reads for acceptance validation (design §4, D4/ADR-0009).

``GET {GALAXY_CATALOG_API_URL}/productSpecification/{id}`` with the
component's **own** M2M token (one client, two audiences — the hub publish
boundary and the catalog read API; catalog reads are auth-only, no Cedar
either side). The base URL is fixed stack configuration — never derived from
request data (no SSRF surface, T-8).

- **Cache:** a plain per-warm-environment TTL dict keyed by the referenced
  **version id** (``{version_id: (expiry, view)}``), TTL **60 s** — active
  versions are immutable in place. **Negative results are never cached** (a
  failure must not stick).
- **Timeouts and retries:** connect 2 s / read 10 s per GET; **no retries in
  the request path** (retry ownership is layered, AGENTS.md §2.4 — the sender
  retries with the same key on the sync entry, SQS redelivery covers the async
  entry).
- **503 mapping:** connection error, timeout, 5xx, or an unexpected status
  (including 401/403 — our own token misconfiguration, treated as
  unavailable) → ``503 CatalogUnavailable``; **nothing is stored** (validation
  runs before the transaction). A catalog **404** is *not* an outage: the
  referenced version does not exist → ``400 InvalidInput`` (the spec scenario).
"""

from __future__ import annotations

import http.client
import json
import logging
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import quote, urlsplit

from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = [
    "CACHE_TTL_S",
    "CatalogClient",
    "CatalogTransport",
    "ProductSpecVersion",
]

logger = logging.getLogger(__name__)

#: The per-warm-environment cache TTL (design §4 — a build detail).
CACHE_TTL_S = 60.0

_CONNECT_TIMEOUT_S = 2.0
_READ_TIMEOUT_S = 10.0
_MAX_RESPONSE_BYTES = 1024 * 1024

_LIFECYCLE_STATES = frozenset({"draft", "test", "active", "retired"})


@dataclass(frozen=True)
class ProductSpecVersion:
    """What the acceptance validation needs from a product specification
    version (design §4 validation rules)."""

    id: str
    version: str
    lifecycle_status: str
    characteristics: tuple[Mapping[str, Any], ...] = ()


class CatalogTransport(Protocol):
    """The HTTP surface :class:`CatalogClient` uses (injectable for tests)."""

    def get(self, *, path: str, headers: dict[str, str]) -> tuple[int, bytes]: ...


class CatalogClient:
    """The bounded catalog read client with the per-version TTL cache."""

    def __init__(
        self,
        *,
        base_url: str,
        token_provider: Callable[[], str] | None = None,
        transport: CatalogTransport | None = None,
        cache_ttl_s: float = CACHE_TTL_S,
    ) -> None:
        parts = urlsplit(base_url)
        if parts.scheme not in ("https", "http") or not parts.hostname:
            raise ValueError("GALAXY_CATALOG_API_URL must be an absolute http(s) URL")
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
        # Per-warm-environment TTL cache keyed by version id (design §4).
        self._cache: dict[str, tuple[float, ProductSpecVersion]] = {}

    def reset_cache(self) -> None:
        """Drop the version cache (test isolation)."""
        self._cache.clear()

    def get_version(self, version_id: str) -> ProductSpecVersion:
        """The referenced product specification version, or raise.

        - a malformed / non-UUID id, or a catalog **404** → ``400
          InvalidInput`` (the version does not exist — not an outage);
        - connection error, timeout, 5xx, 3xx, 401/403 or any other unexpected
          status → ``503 CatalogUnavailable`` (nothing is stored);
        - a successful read is cached for :data:`CACHE_TTL_S`; **negative
          results are never cached**.
        """
        canonical = _canonical_uuid(version_id)
        if canonical is None:
            raise _version_not_found(version_id)
        cached = self._cache.get(canonical)
        if cached is not None and cached[0] > time.monotonic():
            return cached[1]

        token = (
            self._token_provider()
            if self._token_provider is not None
            else _default_token_provider()()
        )
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        path = f"{self._base_path}/productSpecification/{quote(canonical, safe='')}"
        try:
            status, body = self._transport.get(path=path, headers=headers)
        except Exception as exc:  # noqa: BLE001 — any transport error is an
            # outage (T-18): the error names only the exception type.
            logger.warning(
                "catalog lookup failed", extra={"failure": type(exc).__name__}
            )
            raise _unavailable() from None
        if status == 404:
            raise _version_not_found(version_id)
        if status != 200:
            # 5xx, 3xx, 401/403 (own-token misconfiguration) — all treated as
            # unavailable (T-18); the response carries no upstream detail.
            logger.warning(
                "catalog lookup failed", extra={"upstream_status": status // 100}
            )
            raise _unavailable()
        view = self._parse(canonical, body)
        self._cache[canonical] = (time.monotonic() + self._cache_ttl_s, view)
        return view

    @staticmethod
    def _parse(version_id: str, body: bytes) -> ProductSpecVersion:
        try:
            data: Any = json.loads(body)
            if not isinstance(data, dict):
                raise TypeError("body is not a JSON object")
            lifecycle = str(data["lifecycleStatus"])
            if lifecycle not in _LIFECYCLE_STATES:
                raise ValueError
            version = str(data.get("version", ""))
            characteristics = tuple(
                dict(characteristic)
                for characteristic in data.get("characteristics") or []
                if isinstance(characteristic, dict)
            )
        except (ValueError, KeyError, TypeError) as exc:
            logger.warning("catalog returned a malformed body")
            raise _unavailable() from exc
        return ProductSpecVersion(
            id=version_id,
            version=version,
            lifecycle_status=lifecycle,
            characteristics=characteristics,
        )


class _BoundedTransport:
    """The default ``http.client`` transport (see :class:`_HttpTransport`)."""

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

    def get(self, *, path: str, headers: dict[str, str]) -> tuple[int, bytes]:
        cls = (
            http.client.HTTPSConnection if self._secure else http.client.HTTPConnection
        )
        conn = cls(self._host, self._port, timeout=self._connect)
        try:
            conn.request("GET", path, headers=headers)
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


def _canonical_uuid(value: str) -> str | None:
    """The canonical UUID form, or None when the id is not a UUID (excludes
    path tricks without an upstream call — the service-catalog pattern)."""
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        return None


def _version_not_found(version_id: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="InvalidInput",
        message=(
            f"product specification version '{version_id}' does not exist in "
            "the published catalog"
        ),
    )


def _unavailable() -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="CatalogUnavailable",
        message=(
            "Product catalog is unavailable; order not accepted, retry with "
            "the same idempotency key"
        ),
    )


def _default_token_provider() -> Callable[[], str]:
    """The component's M2M token (one client, two audiences — D4/ADR-0009)."""
    from product_ordering import m2m

    return m2m.m2m_token_provider()
