"""The upstream client (service-ordering / product-ordering).

Reads the current service order (the event is a trigger, not a data source —
ADR-0015) and sends fulfillment reports (``firstActivity``, ``workComplete``,
``workPartial``, ``workFailed``, ``workMustStop``, ``assessmentComplete``,
``cancellationConfirmed``) with per-item ``pastPONR`` facts, keyed
``<planId>-<signal>-<generation>``. A ``409`` from the owning component is
logged and retried via redelivery, never fatal. Named-Client Cedar grants
(TM-ORCH-05).

**Scope of this slice (task 4.3):** the service-order read the plan builder
and the amendment handler consume (``GET /serviceOrder/{id}`` with the
component's M2M token). The report path (``fulfillmentStatusReport``) lands
with the coordinator's advance branch (task 6.2) — the signal mapping and
the 409-retry policy are pinned in design › Upstream reporting.

The base URL is fixed stack configuration — never derived from request data
(no SSRF surface). **Timeouts:** connect 2 s / read 5 s per call, no retries
in the request path (retry ownership is layered). **503 mapping:**
connection error, timeout, 5xx or an unexpected status (including 401/403 —
our own token misconfiguration) → ``503 DependencyUnavailable``; a
dependency **404** is *not* an outage → ``404``.
"""

from __future__ import annotations

import http.client
import json
import logging
import time
from typing import Any, Protocol
from urllib.parse import quote, urlsplit

from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = ["ServiceOrderingClient", "ServiceOrderingTransport"]

logger = logging.getLogger(__name__)

_CONNECT_TIMEOUT_S = 2.0
_READ_TIMEOUT_S = 5.0
_MAX_RESPONSE_BYTES = 1024 * 1024


class ServiceOrderingTransport(Protocol):
    """The HTTP surface :class:`ServiceOrderingClient` uses (injectable for
    tests)."""

    def request(
        self,
        *,
        method: str,
        path: str,
        headers: dict[str, str],
        body: str | None = None,
    ) -> tuple[int, bytes]: ...


class ServiceOrderingClient:
    """The bounded service-ordering read client."""

    def __init__(
        self,
        *,
        base_url: str,
        token_provider: Any | None = None,
        transport: ServiceOrderingTransport | None = None,
    ) -> None:
        parts = urlsplit(base_url)
        if parts.scheme not in ("https", "http") or not parts.hostname:
            raise ValueError(
                "GALAXY_SERVICE_ORDERING_API_URL must be an absolute http(s) URL"
            )
        self._secure = parts.scheme == "https"
        self._host = parts.hostname
        self._port = parts.port or (443 if self._secure else 80)
        self._base_path = parts.path.rstrip("/")
        self._token_provider = token_provider
        self._transport: ServiceOrderingTransport = (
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

    def get_service_order(self, service_order_id: str) -> dict[str, Any]:
        """The current service order (post-revision state when a revision
        has been applied — the amendment handler reads it after the
        notification)."""
        encoded = quote(service_order_id, safe="")
        status, body = self._request(
            method="GET",
            path=f"/serviceOrder/{encoded}",
            payload=None,
            what="service order",
        )
        if status == 404:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                message=f"service order '{service_order_id}' does not exist",
            )
        if status != 200:
            self._raise_for_status(status, what="service order")
        return self._parse(body, what="service order")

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
                "service-ordering %s failed",
                what,
                extra={"failure": type(exc).__name__},
            )
            raise _unavailable() from None

    @staticmethod
    def _raise_for_status(status: int, *, what: str) -> None:
        logger.warning(
            "service-ordering %s failed", what, extra={"upstream_status": status // 100}
        )
        raise _unavailable()

    @staticmethod
    def _parse(body: bytes, *, what: str) -> dict[str, Any]:
        try:
            data: Any = json.loads(body)
            if not isinstance(data, dict):
                raise TypeError("body is not a JSON object")
        except (ValueError, TypeError) as exc:
            logger.warning("service-ordering returned a malformed %s body", what)
            raise _unavailable() from exc
        return data


def _unavailable() -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="DependencyUnavailable",
        message="Service ordering is unavailable; plan building not run, retry the trigger",
    )


class _BoundedTransport:
    """The default ``http.client`` transport (connect 2 s / read 5 s, bounded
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
