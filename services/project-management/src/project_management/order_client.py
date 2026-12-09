"""The product-order read client (design §3/§6, D3/ADR-0015 — task 6.1).

``GET {PRODUCT_ORDERING_BASE_URL}/productOrder/{id}`` with the component's
**own** M2M token (the base URL is fixed stack configuration — never derived
from request or event data, no SSRF surface; the base URL includes the
product-ordering API base path ``/tmf-api/productOrderingManagement/v5`` and
the client appends ``/productOrder/{id}`` — the service-ordering convention).

**The event is a trigger, not a data source** (ADR-0015): the consumer reads
the **current** order on every trigger, so a stale, forged or out-of-order
event cannot poison the projection (T5). No cache.

- **Timeouts and retries:** connect 2 s / read 5 s; **no retries in the
  request path** (retry ownership is layered, AGENTS.md §2.4 — the consumer's
  SQS redelivery is the retry layer).
- **Error mapping:** a product-ordering **404** → ``404`` (the order no
  longer exists — a **permanent** consumer rejection); connection error,
  timeout, 5xx or any unexpected status (including 401/403 — our own token
  misconfiguration) → ``503 DependencyUnavailable`` (a **transient** consumer
  failure → redelivery → DLQ after 5).
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable

from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = ["OrderClient", "OrderTransport"]

logger = logging.getLogger(__name__)

_TIMEOUT_S = 5.0
_MAX_RESPONSE_BYTES = 1024 * 1024


@runtime_checkable
class OrderTransport(Protocol):
    """The HTTP surface :class:`OrderClient` uses (injectable for tests)."""

    def get(self, *, url: str, headers: dict[str, str]) -> tuple[int, bytes]: ...


class OrderClient:
    """The bounded product-order read client (no cache — D3)."""

    def __init__(
        self,
        *,
        base_url: str,
        token_provider: Callable[[], str] | None = None,
        transport: OrderTransport | None = None,
    ) -> None:
        parts = urllib.parse.urlsplit(base_url)
        if parts.scheme not in ("https", "http") or not parts.hostname:
            raise ValueError(
                "PRODUCT_ORDERING_BASE_URL must be an absolute http(s) URL"
            )
        self._base = base_url.rstrip("/")
        self._token_provider = token_provider
        self._transport: OrderTransport = (
            transport if transport is not None else _UrllibTransport()
        )

    def get_order(self, order_id: str) -> dict[str, Any]:
        """The current product order resource, or raise.

        - a malformed / non-UUID id → ``400 InvalidInput`` (the boundary
          validation is the caller's job; the client refuses to build a URL
          from a non-UUID value at all);
        - a product-ordering **404** → ``404`` (the order does not exist —
          not an outage);
        - connection error, timeout, 5xx, 3xx, 401/403 or any other
          unexpected status → ``503 DependencyUnavailable``.
        """
        try:
            canonical = str(uuid.UUID(order_id))
        except (ValueError, AttributeError):
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidInput",
                message="orderId must be a UUID",
            ) from None

        token = (
            self._token_provider()
            if self._token_provider is not None
            else _default_token_provider()()
        )
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        url = f"{self._base}/productOrder/{urllib.parse.quote(canonical, safe='')}"
        try:
            status, body = self._transport.get(url=url, headers=headers)
        except Exception as exc:  # noqa: BLE001 — any transport error is an
            # outage: the error names only the exception type.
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
            # unavailable; the response carries no upstream detail.
            logger.warning(
                "product-order read failed", extra={"upstream_status": status // 100}
            )
            raise _unavailable()
        try:
            data: Any = json.loads(body)
            if not isinstance(data, dict):
                raise TypeError("body is not a JSON object")
        except (ValueError, TypeError) as exc:
            logger.warning("product-ordering returned a malformed body")
            raise _unavailable() from exc
        return data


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
        message="Product ordering is unavailable; the trigger will be retried",
    )


def _default_token_provider() -> Callable[[], str]:
    """The component's M2M token (the dedicated publisher client —
    ADR-0003/0004)."""
    from project_management import m2m

    return m2m.m2m_token_provider()
