"""Product-order reads (design §4, D3/ADR-0015 — task 4.1).

``GET {GALAXY_PRODUCT_ORDERING_API_URL}/productOrder/{id}`` with the
component's **own** M2M token (one client, three audiences: the hub's,
ProductOrdering's and ServiceCatalog's ``GALAXY_AUTH_AUDIENCE`` each include
it; product-order reads are auth-only, no Cedar either side). The base URL is
fixed stack configuration — never derived from request data (no SSRF
surface, T-8).

**TM-SO-02:** the id segment is **percent-encoded** when the URL is built
(``urllib.parse.quote(product_order_id, safe='')``) — defense in depth on top
of the boundary UUID validation (the handlers validate every ``productOrderId``
before any outbound call), so the outbound URL can only ever address the
``/productOrder/{uuid}`` route even if a malformed value ever reached the
client.

- **No cache:** the handler reads the **current** order (D3 — an event can be
  stale); caching the order read would defeat the state gate.
- **Timeouts and retries:** connect 2 s / read 10 s; **no retries in the request
  path** (retry ownership is layered, AGENTS.md §2.4).
- **503 mapping:** connection error, timeout, 5xx, or an unexpected status
  (including 401/403 — our own token misconfiguration, treated as
  unavailable) → ``503 DependencyUnavailable``; **nothing is stored**
  (evaluation runs before the transaction). A dependency **404** is *not* an
  outage: the referenced product order does not exist → ``404``.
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

__all__ = ["ProductOrderClient", "ProductOrderTransport"]

logger = logging.getLogger(__name__)

_CONNECT_TIMEOUT_S = 2.0
_READ_TIMEOUT_S = 10.0
_MAX_RESPONSE_BYTES = 1024 * 1024


class ProductOrderTransport(Protocol):
    """The HTTP surface :class:`ProductOrderClient` uses (injectable for
    tests)."""

    def get(self, *, path: str, headers: dict[str, str]) -> tuple[int, bytes]: ...


class ProductOrderClient:
    """The bounded product-order read client (no cache — D3)."""

    def __init__(
        self,
        *,
        base_url: str,
        token_provider: Callable[[], str] | None = None,
        transport: ProductOrderTransport | None = None,
    ) -> None:
        parts = urlsplit(base_url)
        if parts.scheme not in ("https", "http") or not parts.hostname:
            raise ValueError(
                "GALAXY_PRODUCT_ORDERING_API_URL must be an absolute http(s) URL"
            )
        self._secure = parts.scheme == "https"
        self._host = parts.hostname
        self._port = parts.port or (443 if self._secure else 80)
        self._base_path = parts.path.rstrip("/")
        self._token_provider = token_provider
        self._transport: ProductOrderTransport = (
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

    def get_order(self, order_id: str) -> dict[str, Any]:
        """The current product order resource, or raise.

        - a malformed / non-UUID id → ``400 InvalidInput`` (TM-SO-02 — the
          boundary validation is the handler's job; the client refuses to
          build a URL from a non-UUID value at all);
        - a product-ordering **404** → ``404`` (the order does not exist —
          not an outage);
        - connection error, timeout, 5xx, 3xx, 401/403 or any other
          unexpected status → ``503 DependencyUnavailable`` (nothing is
          stored).
        """
        # TM-SO-02 defense in depth: the segment is percent-encoded, and a
        # non-UUID value is refused before any outbound call.
        encoded = _encode_segment(order_id)
        if encoded is None:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="productOrderId must be a UUID",
            )

        token = (
            self._token_provider()
            if self._token_provider is not None
            else _default_token_provider()()
        )
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        path = f"{self._base_path}/productOrder/{encoded}"
        try:
            status, body = self._transport.get(path=path, headers=headers)
        except Exception as exc:  # noqa: BLE001 — any transport error is an
            # outage (T-18): the error names only the exception type.
            logger.warning(
                "product-order read failed", extra={"failure": type(exc).__name__}
            )
            raise _unavailable() from None
        if status == 404:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=f"product order '{order_id}' does not exist",
            )
        if status != 200:
            # 5xx, 3xx, 401/403 (own-token misconfiguration) — all treated as
            # unavailable (T-18); the response carries no upstream detail.
            logger.warning(
                "product-order read failed", extra={"upstream_status": status // 100}
            )
            raise _unavailable()
        return self._parse(order_id, body)

    @staticmethod
    def _parse(order_id: str, body: bytes) -> dict[str, Any]:
        try:
            data: Any = json.loads(body)
            if not isinstance(data, dict):
                raise TypeError("body is not a JSON object")
        except (ValueError, TypeError) as exc:
            logger.warning("product-ordering returned a malformed body")
            raise _unavailable() from exc
        return data


def _encode_segment(value: str) -> str | None:
    """The percent-encoded URL segment for a ``productOrderId`` (TM-SO-02).

    Returns the canonical UUID percent-encoded with ``safe=''`` (so ``/``,
    ``..`` and every other path-significant character is encoded even if a
    malformed value ever reached the client), or None when the value is not a
    UUID.
    """
    from service_ordering.domain import canonical_product_order_id

    canonical = canonical_product_order_id(value)
    if canonical is None:
        return None
    return quote(canonical, safe="")


def _unavailable() -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="DependencyUnavailable",
        message=(
            "Product ordering is unavailable; decomposition not run, retry the trigger"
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


def _default_token_provider() -> Callable[[], str]:
    """The component's M2M token (one client, three audiences — D3/ADR-0015)."""
    from service_ordering import m2m

    return m2m.m2m_token_provider()
